import uuid
from dataclasses import dataclass
from decimal import Decimal

@dataclass
class DomainEvent:
    """Базовый класс для всех доменных событий."""
    pass

@dataclass
class AcquiringPaymentInitiatedEvent(DomainEvent):
    """Событие: Инициирован эквайринговый платеж."""
    order_id: uuid.UUID
    payment_id: uuid.UUID
    amount: Decimal

@dataclass
class CashPaymentInitiatedEvent(DomainEvent):
    """Событие: Инициирован наличный платеж."""
    order_id: uuid.UUID
    payment_id: uuid.UUID
    amount: Decimal
