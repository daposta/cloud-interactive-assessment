"""HTTP adapter for the telecom operator.

    ┌─────────────────────────────────────────────────────────────────┐
    │ PENDING THE SCAFFOLD                                            │
    │                                                                 │
    │ The operator service was not present in the working directory   │
    │ when this was written, so the two constants marked SCAFFOLD     │
    │ below - the endpoint paths and the response status vocabulary - │
    │ are placeholders. Everything else in this file is contract-     │
    │ independent and stays as-is.                                    │
    │                                                                 │
    │ Nothing above this file needs to change when they are corrected.│
    └─────────────────────────────────────────────────────────────────┘

The mapping policy is the part worth reading. It is deliberately pessimistic:
an outcome is only DELIVERED or FAILED when the operator said so unambiguously.
Every timeout, every 5xx, every body we cannot parse becomes UNKNOWN, because
the cost of a wrong guess is real money in one direction or the other.

The single exception is a failure to establish a TCP connection. No bytes of the
request can have been sent, so the vend provably did not happen and the agent's
float can be returned immediately rather than parked in suspense.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from src.application.ports.failures import FailureShape
from src.application.ports.operator import OperatorOutcome, OutcomeKind, VendInstruction
from src.core.money import Money, MoneyError

logger = logging.getLogger(__name__)

# ---- SCAFFOLD: confirm against the provided operator service ----------
DELIVER_PATH = "/vend"
QUERY_PATH = "/vend/{reference}"

# The operator's own status vocabulary, mapped into ours. Anything not listed
# here falls through to UNKNOWN, which is the safe default - an unrecognised
# status must never be read as either success or failure.
_STATUS_MAP: dict[str, str] = {
    "SUCCESS": "DELIVERED",
    "SUCCESSFUL": "DELIVERED",
    "DELIVERED": "DELIVERED",
    "COMPLETED": "DELIVERED",
    "FAILED": "FAILED",
    "REJECTED": "FAILED",
    "DECLINED": "FAILED",
    "INVALID_MSISDN": "FAILED",
    "PENDING": "UNKNOWN",
    "PROCESSING": "UNKNOWN",
    "IN_PROGRESS": "UNKNOWN",
}
# ---- end SCAFFOLD ------------------------------------------------------

# HTTP statuses where the operator definitively rejected the request without
# acting on it. Everything else that is not 2xx is ambiguous.
_DEFINITIVE_REJECTION_STATUSES = frozenset({400, 404, 422})


class HttpOperatorClient:
    """Talks to the real operator over HTTP.

    Never raises for an operator-side problem - the port forbids it. Failures
    become outcomes, so the decision about what a failure *means* stays in one
    reviewable place instead of being spread across exception handlers upstream.
    """

    def __init__(self, base_url: str, *, timeout_seconds: float) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(self._timeout),
                headers={"Content-Type": "application/json"},
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("HttpOperatorClient.start() was never awaited")
        return self._client

    # -- port implementation ---------------------------------------------
    async def deliver(self, instruction: VendInstruction) -> OperatorOutcome:
        payload = {
            "reference": instruction.idempotency_key,
            "msisdn": instruction.msisdn,
            "amount": instruction.amount.kobo,
        }
        return await self._request(
            "POST", DELIVER_PATH, json=payload, reference=instruction.idempotency_key
        )

    async def query(self, idempotency_key: str) -> OperatorOutcome:
        path = QUERY_PATH.format(reference=idempotency_key)
        outcome = await self._request("GET", path, reference=idempotency_key)

        # A 404 means different things on the two endpoints. On a delivery
        # instruction it is a definitive rejection; on a query it cannot
        # distinguish "never delivered" from "no longer retained", so it is
        # reclassified as unknown rather than triggering a refund.
        if outcome.code == FailureShape.REJECTED_BAD_REQUEST.value:
            return self._from_shape(FailureShape.NO_RECORD_ON_QUERY, idempotency_key)
        return outcome

    # -- transport --------------------------------------------------------
    async def _request(
        self, method: str, path: str, *, reference: str, json: dict | None = None
    ) -> OperatorOutcome:
        """Perform the call and name whatever shape comes back.

        Every branch below resolves to exactly one FailureShape, which carries
        its own classification. Nothing here decides what a failure *means* -
        that lives in ports/failures.py and is the same for the delivery path
        and the query path.
        """
        client = self._require_client()
        try:
            response = await client.request(method, path, json=json)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return self._from_shape(FailureShape.CONNECT_REFUSED, reference, str(exc))
        except httpx.TimeoutException as exc:
            # The request went out. This is the case that must never be guessed.
            return self._from_shape(
                FailureShape.RESPONSE_TIMEOUT,
                reference,
                f"no response within {self._timeout}s: {exc}",
            )
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError) as exc:
            return self._from_shape(FailureShape.CONNECTION_RESET, reference, str(exc))
        except httpx.HTTPError as exc:
            return self._from_shape(FailureShape.TRANSPORT_ERROR, reference, str(exc))

        return self._map_response(response, reference=reference)

    def _map_response(self, response: httpx.Response, *, reference: str) -> OperatorOutcome:
        status = response.status_code
        detail = self._error_detail(response)

        if status >= 500:
            return self._from_shape(
                FailureShape.SERVER_ERROR, reference, f"HTTP {status}: {detail}"
            )
        if status == 429:
            return self._from_shape(FailureShape.RATE_LIMITED, reference, detail)
        if status in (401, 403):
            return self._from_shape(FailureShape.NOT_AUTHENTICATED, reference, detail)
        if status == 409:
            return self._from_shape(FailureShape.DUPLICATE_REFERENCE, reference, detail)
        if status in _DEFINITIVE_REJECTION_STATUSES:
            return self._from_shape(FailureShape.REJECTED_BAD_REQUEST, reference, detail)
        if status >= 400:
            # An unenumerated 4xx. Unknown by default, never assumed harmless.
            return self._from_shape(
                FailureShape.UNMAPPED_STATUS, reference, f"HTTP {status}: {detail}"
            )

        body = self._parse_body(response)
        if body is None:
            return self._from_shape(
                FailureShape.MALFORMED_BODY, reference, f"HTTP {status} with an unreadable body"
            )
        return self._map_body(body, reference=reference, http_status=status)

    def _map_body(
        self, body: dict[str, Any], *, reference: str, http_status: int
    ) -> OperatorOutcome:
        raw_status = self._first(body, "status", "state", "result", "transactionStatus")
        mapped = _STATUS_MAP.get(str(raw_status).strip().upper()) if raw_status else None

        operator_reference = self._first(
            body, "operatorReference", "operator_reference", "transactionId", "reference"
        )
        detail = self._first(body, "message", "detail", "description")

        if mapped == "DELIVERED":
            if not operator_reference:
                return self._from_shape(
                    FailureShape.SUCCESS_WITHOUT_REFERENCE, reference, str(detail or "")
                )
            return OperatorOutcome.delivered(
                operator_reference=str(operator_reference),
                delivered_amount=self._parse_amount(body),
                detail=detail,
            )

        if mapped == "FAILED":
            return OperatorOutcome.failed(
                code=FailureShape.REJECTED_BY_OPERATOR.value,
                detail=f"{raw_status}: {detail}" if detail else str(raw_status),
                operator_reference=str(operator_reference) if operator_reference else None,
            )

        if mapped == "UNKNOWN":
            return self._from_shape(
                FailureShape.STILL_PROCESSING, reference, f"operator status {raw_status!r}"
            )

        return self._from_shape(
            FailureShape.UNMAPPED_STATUS,
            reference,
            f"operator status {raw_status!r} is not one we recognise"
            if raw_status
            else f"HTTP {http_status} with no recognisable status field",
        )

    def _from_shape(self, shape: FailureShape, reference: str, detail: str = "") -> OperatorOutcome:
        """Build the outcome a shape dictates. The shape's code travels with it.

        Recording the shape on the vend is what lets an operator incident be
        read off the data later - "these 400 unresolved vends are all
        not_authenticated" is an actionable sentence; "these 400 vends failed"
        is not.
        """
        spec = shape.spec
        message = f"{spec.means}{f': {detail}' if detail else ''}"

        if shape.classification is OutcomeKind.FAILED:
            logger.warning("operator %s for %s - %s", shape.value, reference, message)
            return OperatorOutcome.failed(code=shape.value, detail=message)

        logger.warning("operator outcome unknown (%s) for %s - %s", shape.value, reference, message)
        return OperatorOutcome.unknown(message, code=shape.value)

    # -- parsing helpers ---------------------------------------------------
    @staticmethod
    def _parse_body(response: httpx.Response) -> dict[str, Any] | None:
        try:
            body = response.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    @staticmethod
    def _first(body: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in body and body[key] not in (None, ""):
                return body[key]
        return None

    @classmethod
    def _parse_amount(cls, body: dict[str, Any]) -> Money | None:
        """Read the operator's reported amount, in kobo.

        A float is refused outright rather than rounded or truncated. If the
        operator sends 500.7 we do not know whether it means 500 or 501, and
        ``int(500.7)`` would silently pick one and put it in a balance. Refusing
        gives up the discrepancy check for that vend - which is a small,
        visible loss - instead of asserting a number we made up.

        Integer strings are fine: ``int("500")`` is exact and never goes via a
        float. Bools are refused because ``bool`` is a subclass of ``int``.
        """
        raw = cls._first(body, "amount", "deliveredAmount", "delivered_amount", "value")
        if raw is None:
            return None

        if isinstance(raw, bool):
            logger.warning("operator reported a boolean amount: %r", raw)
            return None

        if isinstance(raw, float):
            logger.warning(
                "operator reported a floating-point amount (%r); refusing to convert it "
                "to kobo - the discrepancy check is skipped for this vend",
                raw,
            )
            return None

        try:
            return Money(int(raw)) if isinstance(raw, int) else Money(int(str(raw).strip()))
        except (TypeError, ValueError, MoneyError):
            logger.warning("operator reported an unparseable amount: %r", raw)
            return None

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return response.text[:200]
        if isinstance(body, dict):
            for key in ("message", "detail", "error", "description"):
                if body.get(key):
                    return str(body[key])
        return str(body)[:200]
