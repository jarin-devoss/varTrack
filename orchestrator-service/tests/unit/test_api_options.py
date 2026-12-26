"""
tests/unit/test_api_options.py

How many processes serve the API and how many requests each answers at once (app/api/options.py), and which of the
processes is the leader that runs what only one may (app/api/leader.py).
"""
from __future__ import annotations

import pytest

from app.api import leader, options


def test_the_defaults_are_one_process_and_sixty_four_requests():
    got = options.resolve({}, {})
    assert (got.processes.value, got.processes.source) == (1, "default")
    assert (got.max_in_flight.value, got.max_in_flight.source) == (64, "default")


def test_the_environment_is_over_the_file_and_the_file_over_the_default():
    got = options.resolve({"VARTRACK_API_PROCESSES": "8"}, {"processes": 2, "max_in_flight": 200})
    assert (got.processes.value, got.processes.source) == (8, "VARTRACK_API_PROCESSES")
    assert (got.max_in_flight.value, got.max_in_flight.source) == (200, "config.cue api.max_in_flight")
    assert options.resolve({}, {"processes": 3}).processes.value == 3


def test_a_key_written_in_camel_case_is_read_too_and_an_empty_variable_is_not_set():
    assert options.resolve({"VARTRACK_API_PROCESSES": " "}, {"maxInFlight": 90}).max_in_flight.value == 90
    assert options.resolve({"VARTRACK_API_PROCESSES": " "}, {}).processes.source == "default"


@pytest.mark.parametrize("env", [{"VARTRACK_API_PROCESSES": "0"}, {"VARTRACK_API_PROCESSES": "65"},
                                 {"VARTRACK_API_PROCESSES": "four"}, {"VARTRACK_API_PROCESSES": "-1"},
                                 {"VARTRACK_API_PROCESSES": "2.5"}, {"VARTRACK_API_MAX_IN_FLIGHT": "0"},
                                 {"VARTRACK_API_MAX_IN_FLIGHT": "10001"}])
def test_a_value_that_is_not_a_whole_number_in_range_stops_the_start_and_names_where_it_was_read(env):
    with pytest.raises(options.ApiOptionError, match=next(iter(env))):
        options.resolve(env, {})


def test_a_bad_value_in_the_file_names_the_key():
    with pytest.raises(options.ApiOptionError, match="config.cue api.processes"):
        options.resolve({}, {"processes": 100})
    with pytest.raises(options.ApiOptionError):
        options.resolve({}, {"processes": True})


def test_it_says_what_it_chose():
    assert options.resolve({"VARTRACK_API_PROCESSES": "4"}, {}).describe() == (
        "api: processes=4 (VARTRACK_API_PROCESSES), max_in_flight=64 (default)")


# ── The leader ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _undecided():
    leader.forget()
    yield
    leader.forget()


def test_with_no_lock_named_the_process_is_the_leader(monkeypatch):
    monkeypatch.delenv(leader.LOCK_ENV, raising=False)
    assert leader.claim() is True and leader.is_leader() is True


def test_the_first_process_to_lock_is_the_leader_and_the_next_is_not(monkeypatch, tmp_path):
    monkeypatch.setenv(leader.LOCK_ENV, str(tmp_path / "api.leader"))
    assert leader.claim() is True
    second = open(tmp_path / "api.leader", "a+")           # another process, as far as the lock can tell
    try:
        assert leader._try_lock(second) is False
    finally:
        second.close()


def test_the_decision_is_made_once(monkeypatch, tmp_path):
    monkeypatch.setenv(leader.LOCK_ENV, str(tmp_path / "api.leader"))
    assert leader.claim() is True
    monkeypatch.setenv(leader.LOCK_ENV, str(tmp_path / "another.leader"))
    assert leader.claim() is True


def test_letting_go_of_the_lock_lets_the_next_process_take_it(monkeypatch, tmp_path):
    monkeypatch.setenv(leader.LOCK_ENV, str(tmp_path / "api.leader"))
    assert leader.claim() is True
    leader.forget()                                          # the leader's process ends
    next_process = open(tmp_path / "api.leader", "a+")
    try:
        assert leader._try_lock(next_process) is True
    finally:
        next_process.close()


def test_a_process_that_finds_the_lock_taken_is_a_follower(monkeypatch, tmp_path):
    path = tmp_path / "api.leader"
    holder = open(path, "a+")
    assert leader._try_lock(holder)
    try:
        monkeypatch.setenv(leader.LOCK_ENV, str(path))
        assert leader.claim() is False and leader.is_leader() is False
    finally:
        holder.close()


def test_the_lock_file_is_named_for_the_port():
    assert leader.lock_path(8000).endswith("vartrack-api-8000.leader")


# ── TLS, as uvicorn takes it ──────────────────────────────────────────────────

def test_plain_http_has_no_tls_options(monkeypatch):
    from app import tls
    from app.config import settings

    monkeypatch.setattr(settings, "MTLS_ENABLED", False, raising=False)
    assert tls.uvicorn_tls_options() == {}


def test_a_certificate_becomes_the_files_uvicorn_takes_and_a_client_ca_makes_it_ask_for_one(monkeypatch):
    import ssl

    from app import tls
    from app.config import settings

    monkeypatch.setattr(settings, "MTLS_ENABLED", True, raising=False)
    monkeypatch.setattr(tls, "_resolve_bundle", lambda s: tls.TLSBundle("c.pem", "k.pem", None))
    assert tls.uvicorn_tls_options() == {"ssl_certfile": "c.pem", "ssl_keyfile": "k.pem"}
    monkeypatch.setattr(tls, "_resolve_bundle", lambda s: tls.TLSBundle("c.pem", "k.pem", "ca.pem"))
    assert tls.uvicorn_tls_options() == {"ssl_certfile": "c.pem", "ssl_keyfile": "k.pem", "ssl_ca_certs": "ca.pem",
                                         "ssl_cert_reqs": int(ssl.CERT_REQUIRED)}
