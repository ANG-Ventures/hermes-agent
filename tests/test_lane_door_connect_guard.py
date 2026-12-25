"""The suite-wide lane-door connect guard in tests/conftest.py (t_cb24c786).

Loopback ports 18810-18834, 4000, 1234, 11434 and 1455 are production lane doors on every pool host, and a
private or tailnet address reaches fleet hosts: the guard refuses both, names the destination, and fails the test at
teardown. A listener the test bound itself stays reachable.
"""

import errno
import os
import socket
import subprocess
import sys
import textwrap

import pytest

from tests.conftest import _LANE_DOOR_PORTS, _lane_door_failure


def _connect(host, port, family=socket.AF_INET):
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        s.connect((host, port))


@pytest.mark.parametrize("port", sorted(_LANE_DOOR_PORTS))
def test_loopback_lane_door_port_is_refused_and_named(_no_lane_door_connect, port):
    with pytest.raises(ConnectionRefusedError, match=f"127.0.0.1:{port} \\(loopback lane-door port\\)"):
        _connect("127.0.0.1", port)
    assert [d for d, _ in _no_lane_door_connect] == [f"127.0.0.1:{port} (loopback lane-door port)"]
    assert _no_lane_door_connect[0][1].startswith("tests/test_lane_door_connect_guard.py:")
    _no_lane_door_connect.clear()  # the guard itself is under test here; do not fail this test at teardown


@pytest.mark.parametrize("host", ["localhost", "::1", "::ffff:127.0.0.1"])
def test_loopback_aliases_are_refused(_no_lane_door_connect, host):
    family = socket.AF_INET if host == "localhost" else socket.AF_INET6
    with socket.socket(family, socket.SOCK_STREAM) as s:
        assert s.connect_ex((host, 18810)) == errno.ECONNREFUSED
    assert _no_lane_door_connect and all("18810 (loopback lane-door port)" in d for d, _ in _no_lane_door_connect)
    _no_lane_door_connect.clear()


def test_private_or_tailnet_address_is_refused(_no_lane_door_connect):
    with pytest.raises(ConnectionRefusedError, match="100.96.183.86:3556 \\(private or tailnet address\\)"):
        _connect("100.96.183.86", 3556)
    assert [d for d, _ in _no_lane_door_connect] == ["100.96.183.86:3556 (private or tailnet address)"]
    _no_lane_door_connect.clear()


@pytest.mark.parametrize("host", ["10.37.10.5", "192.168.1.1", "172.25.0.1", "169.254.1.1", "fd7a:115c:a1e0::1"])
def test_private_lan_and_link_local_addresses_are_refused(_no_lane_door_connect, host):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        assert s.connect_ex((host, 18818)) == errno.ECONNREFUSED
    assert [d for d, _ in _no_lane_door_connect] == [f"{host}:18818 (private or tailnet address)"]
    _no_lane_door_connect.clear()


def test_ec2_metadata_lookup_stays_off_between_tests(_ec2_metadata_off):
    """A background thread that outlives its test runs AWS detection after the per-test env is restored."""
    _ec2_metadata_off.undo()  # the env a leftover thread sees in the gap before the next test
    assert os.environ.get("AWS_EC2_METADATA_DISABLED") == "true"


def test_public_address_is_not_refused():
    from tests.conftest import _connect_refusal

    with socket.socket() as s:
        assert _connect_refusal(s, ("93.184.215.14", 443)) is None  # decided without a real connect
        assert _connect_refusal(s, ("100.96.183.86", 443)) is not None


def test_other_loopback_port_is_allowed(_no_lane_door_connect):
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        _connect("127.0.0.1", srv.getsockname()[1])
    assert _no_lane_door_connect == []


def test_listener_the_test_bound_on_a_lane_door_port_is_allowed(_no_lane_door_connect):
    for port in sorted(_LANE_DOOR_PORTS):  # the first door port no live service holds on this host
        srv = socket.socket()
        try:
            srv.bind(("127.0.0.1", port))
            break
        except OSError:
            srv.close()
    else:
        pytest.skip("every lane-door port is taken on this host: nothing to bind")
    with srv:
        srv.listen(2)
        _connect("127.0.0.1", port)
    assert _no_lane_door_connect == []


def _bind_free_lane_door_port(host="127.0.0.1", family=socket.AF_INET, v6only=None):
    """A socket bound to the first lane-door port no live service holds on this host, else skip."""
    for port in sorted(_LANE_DOOR_PORTS):
        srv = socket.socket(family, socket.SOCK_STREAM)
        try:
            if v6only is not None:
                srv.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, int(v6only))
            srv.bind((host, port))
            return srv, port
        except OSError:
            srv.close()
    pytest.skip("every lane-door port is taken on this host: nothing to bind")


def test_closed_listener_no_longer_exempts_its_port(_no_lane_door_connect):
    srv, port = _bind_free_lane_door_port()
    srv.close()
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) == errno.ECONNREFUSED
    assert [d for d, _ in _no_lane_door_connect] == [f"127.0.0.1:{port} (loopback lane-door port)"]
    _no_lane_door_connect.clear()


def test_wildcard_bind_does_not_exempt_a_remote_host(_no_lane_door_connect):
    with socket.socket() as srv:
        srv.bind(("0.0.0.0", 0))
        port = srv.getsockname()[1]
        with socket.socket() as s:
            assert s.connect_ex(("100.96.183.86", port)) == errno.ECONNREFUSED
    assert [d for d, _ in _no_lane_door_connect] == [f"100.96.183.86:{port} (private or tailnet address)"]
    _no_lane_door_connect.clear()


def test_wildcard_bind_on_a_lane_door_port_exempts_loopback(_no_lane_door_connect):
    srv, port = _bind_free_lane_door_port("0.0.0.0")
    with srv:
        srv.listen(1)
        _connect("127.0.0.1", port)
    assert _no_lane_door_connect == []


def test_bind_in_one_family_does_not_cover_the_other(_no_lane_door_connect):
    if not socket.has_ipv6:
        pytest.skip("no IPv6 on this host")
    try:
        srv, port = _bind_free_lane_door_port("::1", socket.AF_INET6)
    except OSError:
        pytest.skip("cannot bind ::1 on this host")
    with srv, socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) == errno.ECONNREFUSED
    assert [d for d, _ in _no_lane_door_connect] == [f"127.0.0.1:{port} (loopback lane-door port)"]
    _no_lane_door_connect.clear()


def _bind_free_wildcard_v6(v6only):
    if not socket.has_ipv6:
        pytest.skip("no IPv6 on this host")
    try:
        return _bind_free_lane_door_port("::", socket.AF_INET6, v6only=v6only)
    except OSError:
        pytest.skip("cannot bind :: on this host")


def test_v6only_wildcard_bind_does_not_cover_a_mapped_ipv4_destination(_no_lane_door_connect):
    # The mapped connect is routed to IPv4 listeners, which an IPv6-only "::" fake cannot accept.
    srv, port = _bind_free_wildcard_v6(v6only=True)
    with srv, socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        assert s.connect_ex(("::ffff:127.0.0.1", port)) == errno.ECONNREFUSED
    assert [d for d, _ in _no_lane_door_connect] == [f"::ffff:127.0.0.1:{port} (loopback lane-door port)"]
    _no_lane_door_connect.clear()


def test_dual_stack_wildcard_bind_covers_a_mapped_ipv4_destination(_no_lane_door_connect):
    srv, port = _bind_free_wildcard_v6(v6only=False)
    with srv:
        srv.listen(1)
        _connect("::ffff:127.0.0.1", port, socket.AF_INET6)
    assert _no_lane_door_connect == []


def test_v6only_wildcard_bind_covers_localhost_on_an_ipv6_socket(_no_lane_door_connect):
    try:
        resolved = {ai[4][0] for ai in socket.getaddrinfo("localhost", 0, socket.AF_INET6)}
    except OSError:
        resolved = set()
    if resolved != {"::1"}:
        pytest.skip(f"IPv6 localhost does not resolve to ::1 here ({sorted(resolved)})")
    srv, port = _bind_free_wildcard_v6(v6only=True)
    with srv:
        srv.listen(1)
        _connect("localhost", port, socket.AF_INET6)
    assert _no_lane_door_connect == []


def test_ipv4_bind_does_not_cover_localhost_on_an_ipv6_socket(_no_lane_door_connect):
    srv, port = _bind_free_lane_door_port("127.0.0.1")
    with srv, socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        assert s.connect_ex(("localhost", port)) == errno.ECONNREFUSED
    assert [d for d, _ in _no_lane_door_connect] == [f"localhost:{port} (loopback lane-door port)"]
    _no_lane_door_connect.clear()


def test_failure_names_every_destination_and_caller():
    text = _lane_door_failure("tests/x.py::t", [("127.0.0.1:18810 (loopback lane-door port)", "agent/a.py:1")] * 3
                              + [("100.64.0.9:3556 (private or tailnet address)", "tools/b.py:2")])
    assert "tests/x.py::t made 4 real connect(s)" in text
    assert "3x 127.0.0.1:18810 (loopback lane-door port) from agent/a.py:1" in text
    assert "1x 100.64.0.9:3556 (private or tailnet address) from tools/b.py:2" in text


def test_swallowed_refusal_still_fails_the_test_at_teardown(tmp_path):
    """End to end in a child pytest: a test that swallows the refusal still errors at teardown, naming the port;
    the reasoned opt-out marker lifts the guard; the marker without a reason is refused."""
    from tests.conftest import PROJECT_ROOT

    # No test_ prefix: a concurrent pytest collecting tests/ must not pick the probe up; a path given on the
    # command line is collected whatever its name. It stays under tests/ so tests/conftest.py applies to it.
    case = PROJECT_ROOT / "tests" / f"_lane_door_guard_probe_{os.getpid()}.py"
    case.write_text(textwrap.dedent("""
        import socket
        import pytest

        def _try():
            try:
                socket.create_connection(("127.0.0.1", 18811), timeout=1)
            except OSError:
                pass

        def test_swallows():
            _try()

        @pytest.mark.real_connect_ok(reason="probe: exercising the opt-out")
        def test_opted_out():
            from tests.conftest import _connect_guard_state
            assert _connect_guard_state["off"]  # no real connect here: 18811 is a live door on pool hosts

        @pytest.mark.real_connect_ok
        def test_opt_out_without_reason():
            pass
    """))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly", str(case)],
            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=240,
        )
    finally:
        case.unlink(missing_ok=True)
    out = proc.stdout + proc.stderr
    assert "ERROR at teardown of test_swallows" in out, out[-3000:]
    assert "127.0.0.1:18811 (loopback lane-door port)" in out, out[-3000:]
    assert "test_opted_out" not in out.split("short test summary")[-1], out[-3000:]
    assert "real_connect_ok needs reason" in out, out[-3000:]
    assert "2 passed, 2 errors" in out, out[-3000:]
