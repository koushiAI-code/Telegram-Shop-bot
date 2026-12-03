from database import (
    get_payment_by_id,
    get_payment_refund_by_id,
    create_payment_refund,
    process_payment_result,
    create_payment_attempt,
    complete_payment_attempt
)

from datetime import datetime, timedelta, timezone

def calculate_retry_time(attempt_number):

        retry_delays = {
            1: 1,
            2: 5,
            3: 15,
            4: 30
        }

        delay = retry_delays.get(attempt_number)

        if delay is None:
            return None

        return (
            datetime.now(timezone.utc)
            + timedelta(minutes=delay)
        ).isoformat()

class PaymentService:

    def __init__(self, gateway):

        self.gateway = gateway


    def start_payment(self, payment_id):

        payment = get_payment_by_id(payment_id)

        if isinstance(payment, str):
            return {
                "success": False,
                "error": payment
            }

        if payment["status"] != "pending":
            return {
                "success": False,
                "error": "payment_not_available"
            }

        attempt = create_payment_attempt(
            payment_id=payment_id,
            operation="create"
        )

        if not attempt["success"]:
            return {
                "success": False,
                "error": attempt["reason"],
                "payment_id": payment_id
            }

        attempt_id = attempt["attempt_id"]
        lease_token = attempt["lease_token"]
        idempotency_key = attempt["idempotency_key"]

        def record_unknown(error_code):

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="unknown",
                error_code=error_code,
                error_message="Payment creation result is unknown"
            )

            if not completion.get("success"):
                return {
                    "success": False,
                    "error": "attempt_finalization_failed",
                    "details": completion
                }

            return {
                "success": False,
                "status": "unknown",
                "error": error_code,
                "payment_id": payment_id
            }

        try:
            gateway_response = self.gateway.create_payment(
                payment,
                idempotency_key
            )

        except Exception:
            return record_unknown("gateway_connection_error")

        if not isinstance(gateway_response, dict):
            return record_unknown("invalid_gateway_response")

        transaction_id = gateway_response.get("transaction_id")
        payment_url = gateway_response.get("payment_url")

        if (
            type(gateway_response.get("payment_id")) is not int
            or gateway_response["payment_id"] != payment_id
            or gateway_response.get("order_id") != payment["order_id"]
            or type(gateway_response.get("amount")) is not int
            or gateway_response["amount"] != payment["amount"]
            or gateway_response.get("currency") != payment["currency"]
            or gateway_response.get("status") != "pending"
            or not isinstance(transaction_id, str)
            or not transaction_id.strip()
            or not isinstance(payment_url, str)
            or not payment_url.strip()
        ):
            return record_unknown("invalid_gateway_response")

        completion = complete_payment_attempt(
            attempt_id=attempt_id,
            lease_token=lease_token,
            result_status="succeeded",
            gateway_reference=transaction_id.strip(),
            payment_url=payment_url.strip()
        )

        if not completion.get("success"):
            return {
                "success": False,
                "error": "attempt_finalization_failed",
                "details": completion
            }

        return {
            "success": True,
            "payment_id": payment_id,
            "transaction_id": transaction_id.strip(),
            "payment_url": payment_url.strip(),
            "attempt_id": attempt_id
        }


    def verify_payment(self, payment_id):

        payment = get_payment_by_id(payment_id)

        if isinstance(payment, str):
            return {
                "success": False,
                "error": payment
            }

        if payment["status"] not in ("pending", "unknown"):
            return {
                "success": False,
                "error": "payment_not_available"
            }

        if payment["transaction_id"] is None:
            return {
                "success": False,
                "error": "transaction_not_started"
            }

        attempt = create_payment_attempt(
            payment_id=payment_id,
            operation="verify"
        )

        if not attempt["success"]:
            return {
                "success": False,
                "error": attempt["reason"],
                "payment_id": payment_id
            }

        attempt_id = attempt["attempt_id"]
        lease_token = attempt["lease_token"]

        def record_verification_unknown(error_code):

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="unknown",
                error_code=error_code,
                error_message="Payment verification result is unknown"
            )

            if not completion.get("success"):
                return {
                    "success": False,
                    "error": "attempt_finalization_failed",
                    "details": completion
                }

            return {
                "success": False,
                "status": "unknown",
                "error": error_code,
                "payment_id": payment_id,
                "attempt_id": attempt_id
            }

        try:
            gateway_response = self.gateway.verify_payment(
                payment
            )

        except Exception as error:
            next_retry_at = calculate_retry_time(attempt["attempt_number"])
            result_status = "retryable" if next_retry_at else "failed"

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status=result_status,
                error_code="gateway_connection_error",
                error_message=str(error).strip()[:1000] or "Gateway connection error",
                next_retry_at=next_retry_at
            )

            if not completion.get("success"):
                return {
                    "success": False,
                    "error": "attempt_finalization_failed",
                    "details": completion
                }

            return {
                "success": False,
                "status": result_status,
                "error": "gateway_connection_error",
                "payment_id": payment_id,
                "attempt_id": attempt_id
            }

        if not isinstance(gateway_response, dict):
            return record_verification_unknown(
                "invalid_gateway_response"
            )

        gateway_payment_id = gateway_response.get("payment_id")

        if type(gateway_payment_id) is not int or gateway_payment_id <= 0:
            return record_verification_unknown(
                "invalid_gateway_payment_id"
            )

        if gateway_payment_id != payment_id:
            return record_verification_unknown(
                "payment_id_mismatch"
            )

        gateway_transaction_id = gateway_response.get("transaction_id")

        if (
            not isinstance(gateway_transaction_id, str)
            or not gateway_transaction_id.strip()
        ):
            return record_verification_unknown(
                "invalid_gateway_transaction_id"
            )

        if gateway_transaction_id != payment["transaction_id"]:
            return record_verification_unknown(
                "transaction_id_mismatch"
            )

        gateway_order_id = gateway_response.get("order_id")

        if type(gateway_order_id) is not int or gateway_order_id <= 0:
            return record_verification_unknown(
                "invalid_gateway_order_id"
            )

        if gateway_order_id != payment["order_id"]:
            return record_verification_unknown(
                "order_id_mismatch"
            )

        gateway_amount = gateway_response.get("amount")

        if type(gateway_amount) is not int:
            return record_verification_unknown(
                "invalid_gateway_amount"
            )

        if gateway_amount != payment["amount"]:
            return record_verification_unknown(
                "payment_amount_mismatch"
            )

        gateway_currency = gateway_response.get("currency")

        if (
            not isinstance(gateway_currency, str)
            or not gateway_currency.strip()
        ):
            return record_verification_unknown(
                "invalid_gateway_currency"
            )


        if gateway_currency != payment["currency"]:
            return record_verification_unknown(
                "payment_currency_mismatch"
            )

        result = gateway_response.get("status")

        if not isinstance(result, str):
            return record_verification_unknown(
                "invalid_gateway_status"
            )

        if result not in ("paid", "failed", "pending"):
            return record_verification_unknown(
                "invalid_gateway_status"
            )

        completion = complete_payment_attempt(
            attempt_id=attempt_id,
            lease_token=lease_token,
            result_status="succeeded",
            verification_result=result
        )

        if not completion.get("success"):
            return {
                "success": False,
                "error": "attempt_finalization_failed",
                "details": completion
            }

        return {
            "success": True,
            "payment_id": payment_id,
            "gateway_status": result,
            "processing_result": completion["operation_result"],
            "attempt_id": attempt_id
        }


    def refund_payment(self, payment_id, reason=None):

        payment = get_payment_by_id(payment_id)

        if isinstance(payment, str):
            return {
                "success": False,
                "error": payment
            }

        if payment["status"] not in ("paid", "refund_pending"):
            return {
                "success": False,
                "error": "payment_not_refundable"
            }

        refund_result = create_payment_refund(
            payment_id=payment_id,
            reason=reason
        )

        if not refund_result["success"]:
            return {
                "success": False,
                "error": refund_result["reason"],
                "details": refund_result
            }

        refund_id = refund_result["refund_id"]

        refund = get_payment_refund_by_id(refund_id)

        if isinstance(refund, str):
            return {
                "success": False,
                "error": "refund_retrieval_failed",
                "details": refund
            }

        attempt = create_payment_attempt(
            payment_id=payment_id,
            operation="refund",
            refund_id=refund_id
        )

        if not attempt["success"]:
            return {
                "success": False,
                "error": attempt["reason"],
                "refund_id": refund_id
            }

        attempt_id = attempt["attempt_id"]
        lease_token = attempt["lease_token"]
        idempotency_key = attempt["idempotency_key"]

        try:
            gateway_response = self.gateway.refund_payment(
                payment,
                refund,
                idempotency_key
            )

        except Exception as error:

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="unknown",
                error_code="gateway_connection_error",
                error_message=str(error).strip()[:1000] or "Gateway connection error"
            )

            if not completion.get("success"):
                return {
                    "success": False,
                    "error": "attempt_finalization_failed",
                    "details": completion
                }

            return {
                "success": False,
                "status": "unknown",
                "payment_id": payment_id,
                "refund_id": refund_id,
                "attempt_id": attempt_id,
                "error": "gateway_connection_error"
            }

        if not isinstance(gateway_response, dict):
            gateway_response = {}

        gateway_payment_id = gateway_response.get("payment_id")
        gateway_refund_id = gateway_response.get("refund_id")
        gateway_amount = gateway_response.get("amount")
        gateway_currency = gateway_response.get("currency")
        gateway_status = gateway_response.get("status")
        gateway_error_code = gateway_response.get("error_code")
        gateway_error_message = gateway_response.get("error_message")
        gateway_reference = gateway_response.get("gateway_reference")

        if isinstance(gateway_error_code, str):
            gateway_error_code = gateway_error_code.strip()[:100] or None
        else:
            gateway_error_code = None


        if isinstance(gateway_error_message, str):
            gateway_error_message = gateway_error_message.strip()[:1000] or None
        else:
            gateway_error_message = None

        if (
            type(gateway_payment_id) is not int
            or gateway_payment_id != payment_id
            or type(gateway_refund_id) is not int
            or gateway_refund_id != refund_id
            or type(gateway_amount) is not int
            or gateway_amount != refund["amount"]
            or gateway_currency != refund["currency"]
            or gateway_status not in (
                "succeeded",
                "failed",
                "retryable",
                "unknown"
            )
        ):
            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="unknown",
                error_code="invalid_gateway_response",
                error_message="Invalid refund response"
            )

            if not completion.get("success"):
                return {
                    "success": False,
                    "error": "attempt_finalization_failed",
                    "details": completion
                }

            return {
                "success": False,
                "status": "unknown",
                "payment_id": payment_id,
                "refund_id": refund_id,
                "attempt_id": attempt_id,
                "error": "invalid_gateway_response"
            }

        if gateway_status == "succeeded":

            if (
                not isinstance(gateway_reference, str)
                or not gateway_reference.strip()
                or len(gateway_reference.strip()) > 255
            ):
                gateway_status = "unknown"
                gateway_error_code = "invalid_gateway_reference"
                gateway_error_message = "Invalid gateway reference"
                gateway_reference = None


        if gateway_status == "succeeded":

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="succeeded",
                gateway_reference=gateway_reference.strip()
            )

        elif gateway_status == "failed":

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="failed",
                error_code=gateway_error_code or "gateway_refund_failed",
                error_message=gateway_error_message or "Refund failed"
            )

        elif gateway_status == "retryable":

            next_retry_at = calculate_retry_time(
                attempt["attempt_number"]
            )

            if next_retry_at:

                completion = complete_payment_attempt(
                    attempt_id=attempt_id,
                    lease_token=lease_token,
                    result_status="retryable",
                    next_retry_at=next_retry_at,
                    error_code=gateway_error_code or "gateway_temporary_error",
                    error_message=gateway_error_message or "Temporary gateway error"
                )

            else:

                gateway_status = "unknown"
                gateway_error_code = "refund_retry_limit_reached"
                gateway_error_message = (
                    "Refund retry limit reached; reconciliation required"
                )

                completion = complete_payment_attempt(
                    attempt_id=attempt_id,
                    lease_token=lease_token,
                    result_status="unknown",
                    error_code=gateway_error_code,
                    error_message=gateway_error_message
                )

        else:

            completion = complete_payment_attempt(
                attempt_id=attempt_id,
                lease_token=lease_token,
                result_status="unknown",
                error_code=gateway_error_code or "gateway_unknown_result",
                error_message=gateway_error_message or "Unknown refund result"
            )

        if not completion.get("success"):
            return {
                "success": False,
                "error": "attempt_finalization_failed",
                "details": completion
            }


        return {
            "success": gateway_status == "succeeded",
            "status": gateway_status,
            "payment_id": payment_id,
            "refund_id": refund_id,
            "gateway_reference": (
                gateway_reference if gateway_status == "succeeded" else None
            ),
            "attempt_id": attempt_id,
            "next_retry_at": (
                next_retry_at if gateway_status == "retryable" else None
            ),
            "error": gateway_error_code
        }