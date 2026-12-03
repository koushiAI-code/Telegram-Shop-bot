
from abc import ABC, abstractmethod


class PaymentGateway(ABC):

    @abstractmethod
    def create_payment(self, payment, idempotency_key):
        pass

    @abstractmethod
    def verify_payment(self, payment):
        pass

    @abstractmethod
    def refund_payment(self, payment, refund, idempotency_key):
        pass
