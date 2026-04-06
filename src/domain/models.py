from enum import Enum
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional
from dataclasses import dataclass, field
import uuid

from src.domain.events import DomainEvent, AcquiringPaymentInitiatedEvent, CashPaymentInitiatedEvent

CENTS = Decimal('0.01')

@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str = "RUB"

    def __post_init__(self):
        # Округляем до копеек и сохраняем
        object.__setattr__(self, 'amount', Decimal(str(self.amount)).quantize(CENTS, rounding=ROUND_HALF_UP))

    def __add__(self, other: 'Money') -> 'Money':
        if self.currency != other.currency:
            raise ValueError("Нельзя складывать разные валюты")
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: 'Money') -> 'Money':
        if self.currency != other.currency:
            raise ValueError("Нельзя вычитать разные валюты")
        return Money(self.amount - other.amount, self.currency)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        return self.amount == other.amount and self.currency == other.currency

    def __lt__(self, other: 'Money') -> bool:
        if self.currency != other.currency:
            raise ValueError("Нельзя сравнивать разные валюты")
        return self.amount < other.amount

    def __le__(self, other: 'Money') -> bool:
        if self.currency != other.currency:
            raise ValueError("Нельзя сравнивать разные валюты")
        return self.amount <= other.amount

    def __gt__(self, other: 'Money') -> bool:
        if self.currency != other.currency:
            raise ValueError("Нельзя сравнивать разные валюты")
        return self.amount > other.amount

    def __ge__(self, other: 'Money') -> bool:
        if self.currency != other.currency:
            raise ValueError("Нельзя сравнивать разные валюты")
        return self.amount >= other.amount

    def is_zero(self) -> bool:
        return self.amount == Decimal('0.00')

    def is_positive(self) -> bool:
        return self.amount > Decimal('0.00')

class PaymentStatus(Enum):
    UNPAID = "unpaid"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"

class PaymentType(Enum):
    CASH = "cash"
    ACQUIRING = "acquiring"

class PaymentError(Exception):
    ERR_ALREADY_DEPOSITED = "Платеж уже проведен"
    ERR_ALREADY_REFUNDED = "Невозможно вернуть непроведенный платеж"
    ERR_OVERPAYMENT = "Сумма всех платежей по заказу не может превышать сумму заказа"
    ERR_DUPLICATE_EXT_ID = "Платеж с таким external_id уже проведен"

class ConcurrencyError(Exception):
    """Ошибка оптимистичной блокировки (Race Condition)."""
    pass

@dataclass
class Payment:
    """
    Entity внутри Aggregate Order.
    Теперь это "глупое" хранилище данных без ссылки на Order (устранена двунаправленная связь).
    Все операции по изменению состояния делегируются Корню Агрегата (Order).
    """
    amount: Money
    payment_type: PaymentType
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    is_deposited: bool = field(default=False)
    external_id: Optional[str] = field(default=None)

    def __post_init__(self):
        if not self.amount.is_positive():
            raise ValueError("Сумма платежа должна быть строго больше нуля")

    @property
    def auto_deposit(self) -> bool:
        """Флаг: нужно ли проводить платеж сразу при добавлении в заказ."""
        return False

    def get_initiate_events(self, order_id: uuid.UUID) -> List[DomainEvent]:
        """Возвращает события, связанные с инициализацией платежа."""
        return []

class CashPayment(Payment):
    def __init__(self, amount: Money, **kwargs):
        super().__init__(amount=amount, payment_type=PaymentType.CASH, **kwargs)

    @property
    def auto_deposit(self) -> bool:
        return True  # Наличные проводятся сразу

    def get_initiate_events(self, order_id: uuid.UUID) -> List[DomainEvent]:
        return [CashPaymentInitiatedEvent(order_id=order_id, payment_id=self.id, amount=self.amount.amount)]

class AcquiringPayment(Payment):
    def __init__(self, amount: Money, **kwargs):
        super().__init__(amount=amount, payment_type=PaymentType.ACQUIRING, **kwargs)

    def get_initiate_events(self, order_id: uuid.UUID) -> List[DomainEvent]:
        return [AcquiringPaymentInitiatedEvent(order_id=order_id, payment_id=self.id, amount=self.amount.amount)]

class PaymentFactory:
    """Фабрика для создания платежей. Инкапсулирует логику выбора класса."""
    _creators = {
        PaymentType.CASH: CashPayment,
        PaymentType.ACQUIRING: AcquiringPayment
    }

    @classmethod
    def create(cls, payment_type: PaymentType, amount: Money) -> Payment:
        creator = cls._creators.get(payment_type)
        if not creator:
            raise ValueError(f"Неизвестный тип платежа: {payment_type}")
        return creator(amount=amount)

@dataclass
class Order:
    """
    Aggregate Root.
    Умный оркестратор. Управляет состоянием заказа и его платежей.
    """
    amount: Money
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    status: PaymentStatus = field(default=PaymentStatus.UNPAID)
    payments: List['Payment'] = field(default_factory=list)
    version: int = field(default=1)  # Поле для оптимистичной блокировки
    events: List[DomainEvent] = field(default_factory=list, repr=False, compare=False)  # Коллекция доменных событий

    def __post_init__(self):
        if not self.amount.is_positive():
            raise ValueError("Сумма заказа должна быть строго больше нуля")

    @property
    def paid_amount(self) -> Money:
        total = Money(Decimal('0.00'), self.amount.currency)
        for p in self.payments:
            if p.is_deposited:
                total = total + p.amount
        return total

    def _update_status(self) -> None:
        paid = self.paid_amount
        if paid.is_zero():
            self.status = PaymentStatus.UNPAID
        elif paid < self.amount:
            self.status = PaymentStatus.PARTIALLY_PAID
        elif paid == self.amount:
            self.status = PaymentStatus.PAID
        else:
            raise PaymentError(PaymentError.ERR_OVERPAYMENT)

    def process_payment(self, payment: 'Payment') -> None:
        """Оркестрирует проведение платежа и обновление статуса заказа."""
        if payment.is_deposited:
            raise PaymentError(PaymentError.ERR_ALREADY_DEPOSITED)
        
        if payment.external_id:
            for p in self.payments:
                if p.external_id == payment.external_id and p.is_deposited and p.id != payment.id:
                    raise PaymentError(PaymentError.ERR_DUPLICATE_EXT_ID)
        
        if self.paid_amount + payment.amount > self.amount:
            raise PaymentError(PaymentError.ERR_OVERPAYMENT)
            
        payment.is_deposited = True
        if payment not in self.payments:
            self.payments.append(payment)
            
        self._update_status()

    def refund_payment(self, payment: 'Payment') -> None:
        """Оркестрирует возврат платежа и обновление статуса заказа."""
        if not payment.is_deposited:
            raise PaymentError(PaymentError.ERR_ALREADY_REFUNDED)
            
        payment.is_deposited = False
        self._update_status()

    def add_payment(self, payment: 'Payment') -> None:
        """Добавляет платеж в заказ и собирает доменные события."""
        if payment not in self.payments:
            self.payments.append(payment)
            
        if payment.auto_deposit:
            self.process_payment(payment)
            
        new_events = payment.get_initiate_events(self.id)
        self.events.extend(new_events)
