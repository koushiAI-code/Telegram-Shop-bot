from payments.base import PaymentGateway

from database import (
    set_test_payment_result,
    get_test_payment_result
)


class TestPaymentGateway(PaymentGateway):

    def __init__(self):
        self.created_payments = {}
        self.refunded_payments = {}
        self.refund_results = {}

    def create_payment(self, payment, idempotency_key):

        if idempotency_key in self.created_payments:
            return self.created_payments[idempotency_key]

        response = {
            "payment_id": payment["id"],
            "order_id": payment["order_id"],
            "amount": payment["amount"],
            "currency": payment["currency"],
            "transaction_id": f"test_{payment['id']}",
            "payment_url": f"https://test.local/pay/{payment['id']}",
            "idempotency_key": idempotency_key,
            "status": "pending"
        }

        self.created_payments[idempotency_key] = response

        return response

    def verify_payment(self, payment):

        payment_id = payment["id"]

        result = get_test_payment_result(payment_id)

        if result in ("not_found", "pending"):
            result = "pending"
        elif result == "invalid_payment_id":
            result = "error"

        response = {
            "payment_id": payment_id,
            "order_id": payment["order_id"],
            "amount": payment["amount"],
            "currency": payment["currency"],
            "transaction_id": payment["transaction_id"],
            "status": result
        }

        return response


    def refund_payment(self, payment, refund, idempotency_key):

        if idempotency_key in self.refunded_payments:
            return self.refunded_payments[idempotency_key]

        result = self.refund_results.get(
            refund["id"],
            "succeeded"
        )

        response = {
            "payment_id": payment["id"],
            "refund_id": refund["id"],
            "amount": refund["amount"],
            "currency": refund["currency"],
            "idempotency_key": idempotency_key,
            "status": result
        }

        if result == "succeeded":
            response["gateway_reference"] = (
                f"test_refund_{refund['id']}"
            )

        elif result == "failed":
            response["error_code"] = "test_refund_failed"

        elif result == "retryable":
            response["error_code"] = "test_temporary_error"

        elif result == "unknown":
            response["error_code"] = "test_unknown_result"

        if result != "retryable":
            self.refunded_payments[idempotency_key] = response

        return response

    def simulate_result(self, payment_id, result):

        response = set_test_payment_result(
            payment_id,
            result
        )

        if response != "success":
            return {
                "success": False,
                "error": response
            }

        return {
            "success": True,
            "payment_id": payment_id,
            "status": result
        }


    def simulate_refund_result(self, refund_id, result):

        if type(refund_id) is not int or refund_id <= 0:
            return {
                "success": False,
                "error": "invalid_refund_id"
            }

        allowed_results = (
            "succeeded",
            "failed",
            "retryable",
            "unknown"
        )

        if result not in allowed_results:
            return {
                "success": False,
                "error": "invalid_refund_result"
            }

        self.refund_results[refund_id] = result

        return {
            "success": True,
            "refund_id": refund_id,
            "status": result
        }
