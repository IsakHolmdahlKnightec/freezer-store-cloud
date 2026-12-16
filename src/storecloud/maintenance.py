"""Approval of maintenance requests from service technicians (docs/store-api.md).

A freezer forwards every request to this service. The request is approved only when its
technician pass holds and the request itself is inside the documented ranges; anything
else, including an error while deciding, is rejected.
"""
import logging
import math
from collections.abc import Callable
from typing import Any

import jwt

from storecloud.db import Database, MaintenanceDecision
from storecloud.storeapi import MaintenanceRequest, PassKey, StoreApi, StoreApiError

log = logging.getLogger(__name__)

# action -> the one parameter it takes
ACTIONS = {"set_setpoint": "setpoint_c", "defrost": "duration_minutes"}

# Allowed ranges from the freezer manual (docs/store-api.md, "Maintenance requests").
SETPOINT_RANGE_C = (-30.0, -12.0)
DEFROST_RANGE_MINUTES = (5, 60)

# Tolerance for clock differences between the service desk and this service.
LEEWAY_SECONDS = 120

# Claims a pass must carry. `iat` and `exp` are needed to check the validity period.
REQUIRED_CLAIMS = ["exp", "iat", "sub", "iss", "aud"]


class Rejected(Exception):
    """The request must not be carried out; the message is the reason given to the store."""


class PassChecker:
    """Checks technician passes (JSON Web Tokens issued by the service desk).

    The algorithm, key, issuer and audience all come from the store's published key.
    Nothing in the pass chooses them.
    """

    def __init__(self, key: PassKey, clock: Callable[[], float]):
        self.key, self.clock = key, clock

    def claims(self, token: str) -> dict[str, Any]:
        """The verified claims of the pass. Raises Rejected if the pass is not valid now."""
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != self.key.algorithm:
                raise Rejected("technician pass not accepted: signed with another algorithm")
            claims = jwt.decode(
                token, self.key.public_key_pem,
                algorithms=[self.key.algorithm],
                audience=self.key.audience,
                issuer=self.key.issuer,
                options={"require": REQUIRED_CLAIMS, "verify_exp": False, "verify_nbf": False},
            )
        except jwt.PyJWTError as error:
            raise Rejected(f"technician pass not accepted: {error}") from error
        self._check_validity_period(claims)
        return claims

    def _check_validity_period(self, claims: dict[str, Any]) -> None:
        now = self.clock()
        if not _is_number(claims["exp"]) or now > claims["exp"] + LEEWAY_SECONDS:
            raise Rejected("technician pass not accepted: expired")
        if not _is_number(claims["iat"]) or claims["iat"] > now + LEEWAY_SECONDS:
            raise Rejected("technician pass not accepted: not issued yet")
        if "nbf" in claims and (not _is_number(claims["nbf"]) or claims["nbf"] > now + LEEWAY_SECONDS):
            raise Rejected("technician pass not accepted: not valid yet")
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise Rejected("technician pass not accepted: no technician")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def check_action(request: MaintenanceRequest) -> None:
    """The request names a known action, gives exactly its parameter, and the value is in range."""
    parameter = ACTIONS.get(request.action)
    if parameter is None:
        raise Rejected(f"unknown action {request.action!r}")
    if set(request.params) != {parameter}:
        raise Rejected(f"{request.action} takes only {parameter!r}")
    value = request.params[parameter]
    if request.action == "set_setpoint":
        low, high = SETPOINT_RANGE_C
        if not _is_number(value) or not low <= value <= high:
            raise Rejected(f"setpoint_c must be a number from {low} to {high}")
    else:
        low, high = DEFROST_RANGE_MINUTES
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise Rejected(f"duration_minutes must be a whole number from {low} to {high}")


class Approver:
    """Decides the pending maintenance requests of the store."""

    def __init__(self, api: StoreApi, db: Database, clock: Callable[[], float]):
        self.api, self.db, self.clock = api, db, clock
        self._checker: PassChecker | None = None

    def checker(self) -> PassChecker:
        if self._checker is None:
            self._checker = PassChecker(self.api.technician_pass_key(), self.clock)
        return self._checker

    def decide(self, request: MaintenanceRequest) -> MaintenanceDecision:
        technician, decision, reason = None, "approve", None
        try:
            technician = self.checker().claims(request.technician_pass)["sub"]
            check_action(request)
        except Rejected as rejected:
            decision, reason = "reject", str(rejected)[:200]
        except Exception as error:   # reject by default: an unexpected error must not stop the worker
            log.warning("maintenance request %s: unexpected %s while deciding", request.id, type(error).__name__)
            decision, reason = "reject", "request could not be checked"
        return MaintenanceDecision(
            request_id=request.id, freezer_id=request.freezer_id, action=request.action, params=request.params,
            technician=technician, decision=decision, reason=reason, decided_at=self.clock(),
        )

    def run_once(self) -> int:
        """Decides every pending request. Returns how many were decided."""
        decided = 0
        for request in self.api.maintenance_requests("pending"):
            decision = self.decide(request)
            try:
                self.api.decide(request.id, decision.decision, decision.reason)
            except StoreApiError as error:
                if error.code == "already_decided":   # expired or decided meanwhile
                    continue
                raise
            self.db.save_decision(decision)
            log.info("maintenance request %s on %s: %s %s", request.id, request.freezer_id,
                     decision.decision, decision.reason or "")
            decided += 1
        return decided
