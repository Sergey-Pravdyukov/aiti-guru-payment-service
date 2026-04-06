import pytest
import uuid
import json
from decimal import Decimal
from unittest.mock import MagicMock

from src.application.use_cases import PaymentUseCase, OutboxProcessor
from src.domain.models import Order, Money, PaymentType, PaymentError, PaymentFactory
from src.application.interfaces import OutboxMessage
from datetime import datetime, timezone

@pytest.fixture
def mock_uow():
    uow = MagicMock()
    uow.__enter__.return_value = uow
    return uow

@pytest.fixture
def mock_bank_client():
    return MagicMock()

def test_create_payment_order_not_found(mock_uow, mock_bank_client):
    mock_uow.orders.get_by_id.return_value = None
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    with pytest.raises(ValueError, match="Заказ не найден"):
        use_case.create_payment(uuid.uuid4(), Money(Decimal("100.00")), PaymentType.CASH)

def test_sync_payment_order_not_found(mock_uow, mock_bank_client):
    mock_uow.orders.get_by_id.return_value = None
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    with pytest.raises(ValueError, match="Заказ не найден"):
        use_case.sync_payment(uuid.uuid4(), uuid.uuid4())

def test_sync_payment_payment_not_found(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    mock_uow.orders.get_by_id.return_value = order
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    with pytest.raises(ValueError, match="Платеж не найден"):
        use_case.sync_payment(order.id, uuid.uuid4())

def test_sync_payment_not_acquiring(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.CASH, Money(Decimal("100.00")))
    order.payments.append(p)
    mock_uow.orders.get_by_id.return_value = order
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    result = use_case.sync_payment(order.id, p.id)
    assert result == p

def test_sync_payment_no_external_id(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    order.payments.append(p)
    mock_uow.orders.get_by_id.return_value = order
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    result = use_case.sync_payment(order.id, p.id)
    assert result == p

def test_sync_payment_success(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    p.external_id = "ext_123"
    order.payments.append(p)
    mock_uow.orders.get_by_id.return_value = order
    
    mock_bank_client.acquiring_check.return_value = {"status": "SUCCESS"}
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    result = use_case.sync_payment(order.id, p.id)
    
    assert result.is_deposited is True
    mock_uow.commit.assert_called_once()

def test_sync_payment_failed(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    p.external_id = "ext_123"
    p.is_deposited = True
    order.payments.append(p)
    mock_uow.orders.get_by_id.return_value = order
    
    mock_bank_client.acquiring_check.return_value = {"status": "FAILED"}
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    result = use_case.sync_payment(order.id, p.id)
    
    assert result.is_deposited is False
    mock_uow.commit.assert_called_once()

def test_sync_payment_error(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    p.external_id = "ext_123"
    order.payments.append(p)
    mock_uow.orders.get_by_id.return_value = order
    
    mock_bank_client.acquiring_check.side_effect = Exception("Bank error")
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    with pytest.raises(PaymentError, match="Ошибка синхронизации эквайринга"):
        use_case.sync_payment(order.id, p.id)

def test_refund_payment_order_not_found(mock_uow, mock_bank_client):
    mock_uow.orders.get_by_id.return_value = None
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    with pytest.raises(ValueError, match="Заказ не найден"):
        use_case.refund_payment(uuid.uuid4(), uuid.uuid4())

def test_refund_payment_payment_not_found(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    mock_uow.orders.get_by_id.return_value = order
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    with pytest.raises(ValueError, match="Платеж не найден"):
        use_case.refund_payment(order.id, uuid.uuid4())

def test_outbox_processor_max_retries(mock_uow, mock_bank_client):
    msg = OutboxMessage(
        id=uuid.uuid4(),
        event_type="AcquiringPaymentInitiatedEvent",
        payload="{}",
        created_at=datetime.now(timezone.utc),
        error_count=3
    )
    mock_uow.outbox.get_unprocessed.return_value = [msg]
    
    processor = OutboxProcessor(uow=mock_uow, bank_client=mock_bank_client)
    processor.process_pending_messages()
    
    # Should not process
    mock_bank_client.acquiring_start.assert_not_called()

def test_outbox_processor_error(mock_uow, mock_bank_client):
    order_id = uuid.uuid4()
    payment_id = uuid.uuid4()
    payload = json.dumps({
        "order_id": str(order_id),
        "payment_id": str(payment_id),
        "amount": "100.00"
    })
    msg = OutboxMessage(
        id=uuid.uuid4(),
        event_type="AcquiringPaymentInitiatedEvent",
        payload=payload,
        created_at=datetime.now(timezone.utc)
    )
    mock_uow.outbox.get_unprocessed.return_value = [msg]
    mock_bank_client.acquiring_start.side_effect = Exception("Network error")
    
    processor = OutboxProcessor(uow=mock_uow, bank_client=mock_bank_client)
    processor.process_pending_messages()
    
    mock_uow.outbox.mark_failed.assert_called_once_with(msg.id, "Network error")

def test_process_webhook_unknown_external_id(mock_uow, mock_bank_client):
    mock_uow.orders.get_by_payment_external_id.return_value = None
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    use_case.process_webhook("ext_123", "SUCCESS")
    mock_uow.commit.assert_not_called()

def test_process_webhook_payment_not_found(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    mock_uow.orders.get_by_payment_external_id.return_value = order
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    
    use_case.process_webhook("ext_123", "SUCCESS")
    mock_uow.commit.assert_not_called()

def test_process_webhook_success(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    p.external_id = "ext_123"
    order.payments.append(p)
    mock_uow.orders.get_by_payment_external_id.return_value = order
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    use_case.process_webhook("ext_123", "SUCCESS")
    
    assert p.is_deposited is True
    mock_uow.commit.assert_called_once()

def test_process_webhook_refunded(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    p.external_id = "ext_123"
    p.is_deposited = True
    order.payments.append(p)
    mock_uow.orders.get_by_payment_external_id.return_value = order
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    use_case.process_webhook("ext_123", "REFUNDED")
    
    assert p.is_deposited is False
    mock_uow.commit.assert_called_once()

def test_process_webhook_ignored_status(mock_uow, mock_bank_client):
    order = Order(amount=Money(Decimal("100.00")))
    p = PaymentFactory.create(PaymentType.ACQUIRING, Money(Decimal("100.00")))
    p.external_id = "ext_123"
    order.payments.append(p)
    mock_uow.orders.get_by_payment_external_id.return_value = order
    
    use_case = PaymentUseCase(uow=mock_uow, bank_client=mock_bank_client)
    use_case.process_webhook("ext_123", "UNKNOWN_STATUS")
    
    assert p.is_deposited is False
    mock_uow.commit.assert_called_once()
