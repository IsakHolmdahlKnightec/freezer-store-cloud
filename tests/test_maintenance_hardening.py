"""Attacks on maintenance approval (threat note 7gbj, weaknesses W1-W6) and genuine requests that must still pass."""
import base64
import hashlib
import hmac
import json
import logging
import math

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from storecloud.storeapi import PassKey


def sign(store, claims: dict, algorithm: str = "EdDSA"):
    """A pass signed with the store's own service-desk key, with exactly these claims (no defaults added)."""
    return jwt.encode(claims, store._key, algorithm=algorithm)   # the test signs as the service desk


def hs256_with_public_key(claims: dict, public_pem: bytes) -> str:
    """An attacker's HS256 pass: the published public key used as the HMAC secret (PyJWT refuses to make these)."""
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(public_pem, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


def good_claims(store, **changes):
    now = int(store.clock())
    claims = {"iss": "service-desk", "aud": store.id, "sub": "tech-0417", "iat": now - 30, "exp": now + 600,
              "jti": "t1"}
    return claims | changes


def without(claims: dict, *names: str) -> dict:
    return {key: value for key, value in claims.items() if key not in names}


def decision_of(client, request_id: str) -> dict:
    return next(d for d in client.get("/maintenance-requests").json() if d["request_id"] == request_id)


# --- W1: an unsigned pass ------------------------------------------------------------------------

def test_rejects_unsigned_alg_none_pass(worker, client, store):
    token = jwt.encode(good_claims(store), None, algorithm="none")
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0
    assert decision_of(client, request.id)["decision"] == "reject"


# --- W2: the pass chooses its own algorithm or key -----------------------------------------------

def test_rejects_hs256_pass_keyed_with_the_published_public_key(worker, client, store):
    public_pem = store.pass_key().public_key_pem.encode()
    token = hs256_with_public_key(good_claims(store), public_pem)
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0
    assert decision_of(client, request.id)["decision"] == "reject"


def test_rejects_pass_with_algorithm_not_published_by_store(worker, store):
    token = jwt.encode(good_claims(store), Ed25519PrivateKey.generate(), algorithm="EdDSA")
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert store.freezer_state("frys-02").defrosting is False
    assert len(store.maintenance_requests("rejected")) == 1


def test_rejects_pass_signed_with_another_algorithm_than_published(worker, store):
    # The store publishes EdDSA; an RS256 pass made with a fresh RSA key must not be accepted.
    from cryptography.hazmat.primitives.asymmetric import rsa
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(good_claims(store), rsa_key, algorithm="RS256")
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 1


# --- W3: validity period -------------------------------------------------------------------------

def test_rejects_expired_pass(worker, client, store, clock):
    token = store.mint_pass(exp=int(clock()) - 300)
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0
    assert decision_of(client, request.id)["decision"] == "reject"


def test_rejects_pass_without_exp(worker, store):
    token = sign(store, without(good_claims(store), "exp"))
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_rejects_pass_without_iat(worker, store):
    token = sign(store, without(good_claims(store), "iat"))
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_rejects_pass_not_yet_valid(worker, store, clock):
    token = store.mint_pass(iat=int(clock()) + 3600, exp=int(clock()) + 7200)
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_rejects_pass_with_nbf_in_the_future(worker, store, clock):
    token = store.mint_pass(nbf=int(clock()) + 3600)
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 1


# --- W4: the pass is for another store, or does not say which ------------------------------------

def test_rejects_pass_for_another_store(worker, store):
    token = store.mint_pass(aud="ica-someone-else")
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_rejects_pass_without_audience(worker, store):
    token = sign(store, without(good_claims(store), "aud"))
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_rejects_pass_without_issuer(worker, store):
    token = sign(store, without(good_claims(store), "iss"))
    store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20}, technician_pass=token)
    worker.run_once()
    assert len(store.maintenance_requests("rejected")) == 1


# --- W6: the technician, and errors while deciding ----------------------------------------------

@pytest.mark.parametrize("technician", ["missing", "", 42])
def test_rejects_pass_without_a_technician(worker, store, technician):
    claims = without(good_claims(store), "sub") if technician == "missing" else good_claims(store, sub=technician)
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=sign(store, claims))
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_unexpected_error_in_pass_check_rejects_instead_of_crashing(worker, client, store, monkeypatch):
    # A broken key from the store must not stop the worker: the request is rejected.
    monkeypatch.setattr(store, "pass_key", lambda: PassKey(algorithm="EdDSA", issuer="service-desk",
                                                            audience=store.id, public_key_pem="not a key"))
    request = store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0})
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0
    assert decision_of(client, request.id)["decision"] == "reject"


def test_unexpected_error_while_deciding_rejects_instead_of_crashing(worker, client, store, monkeypatch):
    def broken(self, token):
        raise RuntimeError("boom")
    monkeypatch.setattr("storecloud.maintenance.PassChecker.claims", broken)
    request = store.enqueue_request("frys-01", "defrost", {"duration_minutes": 20})
    worker.run_once()
    assert decision_of(client, request.id)["decision"] == "reject"


# --- W5: the request values -----------------------------------------------------------------------

@pytest.mark.parametrize("value", [47.0, -30.0001, -11.9, math.nan, math.inf, -math.inf, True, "-21"])
def test_rejects_setpoint_out_of_range(worker, store, value):
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": value})
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0
    assert len(store.maintenance_requests("rejected")) == 1


@pytest.mark.parametrize("value", [0, 4, 61, -5, 1e9, 20.5, math.nan, math.inf, True, "20"])
def test_rejects_defrost_out_of_range(worker, store, value):
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": value})
    worker.run_once()
    assert store.freezer_state("frys-02").defrosting is False
    assert len(store.maintenance_requests("rejected")) == 1


@pytest.mark.parametrize("params", [
    {"setpoint_c": -21.0, "freezer_mode": "off"},
    {"setpoint_c": -21.0, "duration_minutes": 20},
])
def test_rejects_setpoint_with_extra_parameters(worker, store, params):
    store.enqueue_request("frys-01", "set_setpoint", params)
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


def test_rejects_defrost_with_extra_parameters(worker, store):
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": 20, "setpoint_c": -21.0})
    worker.run_once()
    assert store.freezer_state("frys-02").defrosting is False


@pytest.mark.parametrize("action", ["open_door", "", "SET_SETPOINT"])
def test_rejects_unknown_action(worker, store, action):
    store.enqueue_request("frys-01", action, {"setpoint_c": -21.0})
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0
    assert len(store.maintenance_requests("rejected")) == 1


# --- Genuine requests stay approved ---------------------------------------------------------------

@pytest.mark.parametrize("value", [-30.0, -21.0, -12.0, -12.0001])
def test_genuine_setpoint_inside_the_range_is_approved(worker, store, value):
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": value})
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == value


@pytest.mark.parametrize("minutes", [5, 20, 60])
def test_genuine_defrost_inside_the_range_is_approved(worker, store, minutes):
    store.enqueue_request("frys-02", "defrost", {"duration_minutes": minutes})
    worker.run_once()
    assert store.freezer_state("frys-02").defrosting is True


def test_pass_issued_60_seconds_ahead_of_the_service_clock_is_approved(worker, store, clock):
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0},
                          technician_pass=store.mint_pass(iat=int(clock()) + 60))
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -21.0


def test_pass_expired_60_seconds_ago_is_approved_within_leeway(worker, store, clock):
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0},
                          technician_pass=store.mint_pass(exp=int(clock()) - 60))
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -21.0


def test_pass_far_outside_the_leeway_is_rejected(worker, store, clock):
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0},
                          technician_pass=store.mint_pass(exp=int(clock()) - 121))
    worker.run_once()
    assert store.freezers["frys-01"].setpoint_c == -18.0


# --- No secrets in logs ---------------------------------------------------------------------------

def test_tokens_are_not_logged(worker, store, caplog):
    caplog.set_level(logging.DEBUG)
    token = store.mint_pass()
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": -21.0}, technician_pass=token)
    store.enqueue_request("frys-01", "set_setpoint", {"setpoint_c": 47.0}, technician_pass=store.mint_pass())
    worker.run_once()
    assert token not in caplog.text
