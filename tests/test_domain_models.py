import pytest
from decimal import Decimal
import uuid
from src.domain.models import (
    Money, PaymentType, PaymentStatus, PaymentError, ConcurrencyError,
    Payment, CashPayment, AcquiringPayment, PaymentFactory, Order
)

def test_money_operations():
    m1 = Money(Decimal("100.00"), "RUB")
    m2 = Money(Decimal("50.00"), "RUB")
    m_usd = Money(Decimal("50.00"), "USD")

    # Add
    assert (m1 + m2).amount == Decimal("150.00")
    with pytest.raises(ValueError, match="Нельзя складывать разные валюты"):
        m1 + m_usd

    # Sub
    assert (m1 - m2).amount == Decimal("50.00")
    with pytest.raises(ValueError, match="Нельзя вычитать разные валюты"):
        m1 - m_usd

    # Eq
    assert m1 == Money(Decimal("100.00"), "RUB")
    assert m1 != m_usd
    assert m1 != "100.00"

    # Lt
    assert m2 < m1
    with pytest.raises(ValueError, match="Нельзя сравнивать разные валюты"):
        m1 < m_usd

    # Le
    assert m2 <= m1
    assert m1 <= m1
    with pytest.raises(ValueError, match="Нельзя сравнивать разные валюты"):
        m1 <= m_usd

    # Gt
    assert m1 > m2
    with pytest.raises(ValueError, match="Нельзя сравнивать разные валюты"):
        m1 > m_usd

    # Ge
    assert m1 >= m2
    assert m1 >= m1
    with pytest.raises(ValueError, match="Нельзя сравнивать разные валюты"):
        m1 >= m_usd

def test_payment_creation():
    with pytest.raises(ValueError, match="Сумма платежа должна быть строго больше нуля"):
        Payment(amount=Money(Decimal("-10.00")), payment_type=PaymentType.CASH)
        
    p = Payment(amount=Money(Decimal("10.00")), payment_type=PaymentType.CASH)
    assert p.auto_deposit is False
    assert p.get_initiate_events(uuid.uuid4()) == []

def test_payment_factory():
    cash = PaymentFactory.create(PaymentType.CASH, Money(Decimal("100.00")))
    assert isinstance(cash, CashPayment)
    
    acq = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    assert isinstance(acq, AcquiringPayment)
    
    with pytest.raises(ValueError, match="Неизвестный тип платежа"):
        PaymentFactory.create("unknown", Money(Decimal("100.00")))

def test_order_creation():
    with pytest.raises(ValueError, match="Сумма заказа должна быть строго больше нуля"):
        Order(amount=Money(Decimal("-10.00")))

def test_order_process_payment_errors():
    order = Order(amount=Money(Decimal("100.00")))
    
    # Already deposited
    p1 = PaymentFactory.create(PaymentType.CASH, Money(Decimal("50.00")))
    p1.is_deposited = True
    with pytest.raises(PaymentError, match=PaymentError.ERR_ALREADY_DEPOSITED):
        order.process_payment(p1)
        
    # Overpayment
    p2 = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("150.00")))
    with pytest.raises(PaymentError, match=PaymentError.ERR_OVERPAYMENT):
        order.process_payment(p2)
        
    # Duplicate external ID
    p3 = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("50.00")))
    p3.external_id = "ext_123"
    order.process_payment(p3)
    
    p4 = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("50.00")))
    p4.external_id = "ext_123"
    with pytest.raises(PaymentError, match=PaymentError.ERR_DUPLICATE_EXT_ID):
        order.process_payment(p4)

def test_order_refund_payment_errors():
    order = Order(amount=Money(Decimal("100.00")))
    p1 = PaymentFactory.create(PaymentType.CASH, Money(Decimal("50.00")))
    
    with pytest.raises(PaymentError, match=PaymentError.ERR_ALREADY_REFUNDED):
        order.refund_payment(p1)

def test_order_update_status_overpayment():
    order = Order(amount=Money(Decimal("100.00")))
    p1 = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    order.payments.append(p1)
    p1.is_deposited = True
    
    p2 = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("50.00")))
    order.payments.append(p2)
    p2.is_deposited = True
    
    with pytest.raises(PaymentError, match=PaymentError.ERR_OVERPAYMENT):
        order._update_status()
