"""API request and response models.

Two layers of validation, deliberately separated:

* **Here** - structural validity. Is this a positive integer number of kobo? Is
  this an agent id that can safely become a ledger account name? These rules are
  properties of the protocol and never change between deployments.
* **In the command handlers** - business limits. ``MIN_VEND_KOBO`` and
  ``MAX_VEND_KOBO`` are configuration, so a deployment can tighten them without
  changing the API contract.

Amounts cross the wire as integer kobo, typed ``StrictInt`` so a JSON float is
*rejected* rather than coerced. Plain ``int`` would quietly accept ``500.0`` and
turn it into 500 - a float that got within one coercion of a balance. It would
also accept ``true`` as 1, since bool is a subclass of int in Python.

There is no float anywhere in this contract. A client that sends 500.10 naira as
a JSON number is one rounding mode away from a discrepancy nobody can explain
later, so it gets a 422 instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import Path
from pydantic import BaseModel, ConfigDict, Field, StrictInt

# JSON numbers above 2**53 - 1 cannot be represented exactly in a JavaScript
# client, so a larger value may already have been corrupted before it reached
# us. We refuse it rather than store a number we cannot trust. The *business*
# ceiling is MAX_VEND_KOBO, which is configuration and lives in the handler.
MAX_SAFE_JSON_INT = 2**53 - 1


class StrictRequest(BaseModel):
    """Base for every request body.

    ``extra="forbid"`` is the important part. By default Pydantic silently drops
    unknown fields, so a client sending ``{"amount_kobo": 500, "amount_naira": 5}``
    - or simply misspelling ``amount_kobo`` - would be told everything was fine
    while the field it cared about was thrown away. For a request that moves
    money, silence is the wrong answer to "I do not understand this".

    ``str_strip_whitespace`` means a whitespace-only string collapses to empty
    and fails its ``min_length``, so "   " is never mistaken for a value.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# -- shared field types --------------------------------------------------
Kobo = Annotated[
    StrictInt,
    Field(
        gt=0,
        le=MAX_SAFE_JSON_INT,
        description="Amount in kobo. A positive integer - never zero, never a decimal.",
    ),
]

# Constraints are defined ONCE and reused for both bodies and path parameters.
#
# They have to be applied differently: `Annotated[str, Field(...)]` works in a
# request body, but FastAPI silently IGNORES it on a path parameter - the
# constraints have to be on `Path(...)` itself. Sharing the values here means the
# two forms cannot drift apart, which is the failure that mattered: an agent id
# rejected in a body was sailing through in `/agents/{agent_id}/topup`.
#
# An agent id becomes part of a ledger account name, `agent_float:{id}`. A colon
# would make that name ambiguous, and an id like "agent_float:AGT-1" could
# collide with another agent's account. An agent id must never reshape the books.
AGENT_ID = {"min_length": 1, "max_length": 64, "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]*$"}

# Permissive on shape but strict on character set and length. An id we issued
# always matches; a well-formed id we have never seen still gets an honest 404
# rather than a 422. What this stops is the rest: control characters, quotes,
# and 500-character values that would be logged in full before anything looked
# at them.
VEND_ID = {"min_length": 1, "max_length": 64, "pattern": r"^[A-Za-z0-9_-]+$"}

AgentId = Annotated[str, Field(**AGENT_ID, examples=["AGT-001"])]
AgentIdPath = Annotated[str, Path(**AGENT_ID, examples=["AGT-001"])]
VendIdPath = Annotated[str, Path(**VEND_ID, examples=["vnd_0f9c4a1b2d3e4f5a6b7c8d9e0f1a2b3c"])]

Msisdn = Annotated[
    str,
    Field(
        min_length=7,
        max_length=20,
        # Digits, with the separators people actually type. Normalisation to
        # E.164 happens in the domain; this only rejects what is structurally
        # not a phone number, so obvious rubbish never reaches it.
        pattern=r"^\+?[0-9][0-9 ()\-]*$",
        examples=["08031234567"],
    ),
]

#: Upper bound on any page or batch size. Prevents a caller asking for a sweep
#: or a listing large enough to matter, without needing a business rule.
MAX_PAGE_SIZE = 500

ClientReference = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        # Printable ASCII only: this value is an idempotency key, echoed in logs
        # and stored, so control characters and newlines have no business in it.
        pattern=r"^[\x20-\x7E]+$",
        examples=["kiosk-7-20260828-0001"],
        description=(
            "Caller-supplied idempotency key, unique per agent. Retrying with "
            "the same value returns the original vend instead of vending twice."
        ),
    ),
]


# -- requests ------------------------------------------------------------
class RegisterAgentRequest(StrictRequest):
    """Register an agent.

    `agent_id` carries AGENT_ID: 1-64 chars, `^[A-Za-z0-9][A-Za-z0-9._-]*$`.
    """

    agent_id: AgentId
    name: str = Field(min_length=1, max_length=200, examples=["Ada's Kiosk, Yaba"])


class TopUpRequest(StrictRequest):
    """Credit an agent's float.

    `amount_kobo` carries Kobo: StrictInt, `> 0`, `<= 2**53 - 1`.
    """

    amount_kobo: Kobo = Field(examples=[10_000_00])


class SubmitVendRequest(StrictRequest):
    r"""Vend airtime.

    The constraints are in the type aliases rather than on the fields below, so
    that a body and a path parameter cannot drift apart. Spelled out, because a
    reader should not have to go and look:

        agent_id          1-64 chars, ``^[A-Za-z0-9][A-Za-z0-9._-]*$``.
                          No colon: it becomes ``agent_float:{id}`` in the ledger.
        msisdn            7-20 chars, ``^\+?[0-9][0-9 ()-]*$``. Normalised to
                          E.164 in the domain; this only rejects non-numbers.
        amount_kobo       StrictInt, ``> 0``, ``<= 2**53 - 1``. Never zero, never
                          negative, never a float or a bool. The MIN/MAX vend
                          limits are configuration and live in the handler.
        client_reference  1-128 printable ASCII. The idempotency key.

    Inherited from StrictRequest: unknown fields are rejected rather than
    dropped, and whitespace-only strings collapse to empty and fail min_length.
    """

    agent_id: AgentId
    msisdn: Msisdn
    amount_kobo: Kobo = Field(examples=[500_00])
    client_reference: ClientReference


class ResolveVendRequest(StrictRequest):
    # A Literal, not a string checked later: the only two answers a human can
    # give are settle or refund, and the API should say so in its schema.
    resolution: Literal["DELIVERED", "FAILED"] = Field(examples=["DELIVERED"])
    actor: str = Field(
        min_length=1,
        max_length=100,
        examples=["ops.chinedu"],
        description="Who is making this call. Manual resolutions are attributed.",
    )
    note: str = Field(
        min_length=1,
        max_length=500,
        examples=["Confirmed on operator portal, txn OP-88213"],
        description="The evidence this decision rests on.",
    )


# -- responses -----------------------------------------------------------
class VendResponse(BaseModel):
    vend_id: str
    agent_id: str
    msisdn: str
    amount_kobo: StrictInt
    status: str
    client_reference: str
    operator_reference: str | None = None
    reconcile_attempts: int = 0
    money_in_suspense_kobo: int = 0
    last_error: str | None = None
    #: The operator failure shape that last stopped this vend resolving.
    last_failure_shape: str | None = None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None


class SubmitVendResponse(BaseModel):
    vend_id: str
    status: str
    replayed: bool = Field(
        description="True when this was a replay of an earlier request with the same key."
    )
    message: str


class VendListResponse(BaseModel):
    count: int
    vends: list[VendResponse]


class AgentResponse(BaseModel):
    agent_id: str
    name: str
    created: bool


class TopUpResponse(BaseModel):
    agent_id: str
    transfer_id: str
    balance_kobo: int


class BalanceResponse(BaseModel):
    agent_id: str
    name: str
    available_kobo: int
    available: str
    in_suspense_kobo: int
    in_suspense: str


class ErrorResponse(BaseModel):
    code: str
    message: str
    context: dict = Field(default_factory=dict)
