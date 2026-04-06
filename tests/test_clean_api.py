import os
os.environ["TESTING"] = "1"

import pytest
from fastapi.testclient import TestClient
from decimal import Decimal
import uuid
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import fakeredis

# Подменяем redis_client до импорта api
import src.presentation.api
src.presentation.api.redis_client = fakeredis.FakeRedis(decode_responses=True)

from src.presentation.api import app, TEST_ORDER_ID, get_uow, get_use_case, get_outbox_processor, redis_client
from src.application.use_cases import PaymentUseCase, OutboxProcessor
from src.domain.models import Order, Money
from src.infrastructure.db_adapter import SqlAlchemyUnitOfWork, Base
from src.application.interfaces import IBankAPIClient
import fakeredis

class FakeBankAPIClient(IBankAPIClient):
    def acquiring_start(self, order_id: str, amount: Money) -> str:
        return f"bank_{uuid.uuid4()}"
        
    def acquiring_check(self, bank_payment_id: str) -> dict:
        return {"status": "SUCCESS"}

# Тестовая БД
SQLALCHEMY_DATABASE_URL = "sqlite:///./test_api.db"
test_engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

def override_get_uow():
    return SqlAlchemyUnitOfWork(TestingSessionLocal)

@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    # Создаем тестовый заказ
    with override_get_uow() as uow:
        if not uow.orders.get_by_id(TEST_ORDER_ID):
            uow.orders.save(Order(amount=Money(amount=Decimal('1000.00'), currency="RUB"), id=TEST_ORDER_ID))
            uow.commit()
    yield
    Base.metadata.drop_all(bind=test_engine)

@pytest.fixture
def test_order_id():
    return TEST_ORDER_ID

from fastapi import Depends

@pytest.fixture
def client():
    # Очищаем fake redis перед каждым тестом
    redis_client.flushall()
    
    bank_client = FakeBankAPIClient()
    
    def override_get_use_case(uow: SqlAlchemyUnitOfWork = Depends(override_get_uow)):
        return PaymentUseCase(uow=uow, bank_client=bank_client)
        
    def override_get_outbox_processor(uow: SqlAlchemyUnitOfWork = Depends(override_get_uow)):
        return OutboxProcessor(uow=uow, bank_client=bank_client)
    
    app.dependency_overrides[get_uow] = override_get_uow
    app.dependency_overrides[get_use_case] = override_get_use_case
    app.dependency_overrides[get_outbox_processor] = override_get_outbox_processor
    
    with TestClient(app) as c:
        yield c
        
    app.dependency_overrides.clear()

def test_get_order(client, test_order_id):
    response = client.get(f"/orders/{test_order_id}")
    assert response.status_code == 200
    data = response.json()
    assert Decimal(data["amount"]["amount"]) == Decimal("1000.00")
    assert data["amount"]["currency"] == "RUB"

def test_missing_idempotency_key(client, test_order_id):
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "cash"}
    response = client.post(f"/orders/{test_order_id}/payments", json=payload)
    assert response.status_code == 400

def test_create_cash_payment(client, test_order_id):
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "cash"}
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    response = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers)
    assert response.status_code == 200
    assert response.json()["is_deposited"] is True

def test_idempotency_duplicate_request(client, test_order_id):
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "cash"}
    idem_key = str(uuid.uuid4())
    headers = {"Idempotency-Key": idem_key}
    
    response1 = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers)
    assert response1.status_code == 200
    payment_id_1 = response1.json()["id"]
    
    response2 = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers)
    assert response2.status_code == 200
    payment_id_2 = response2.json()["id"]
    
    assert payment_id_1 == payment_id_2
    
    order_resp = client.get(f"/orders/{test_order_id}")
    assert len(order_resp.json()["payments"]) == 1

def test_create_acquiring_payment_with_outbox(client, test_order_id):
    payload = {"amount": {"amount": "500.00", "currency": "RUB"}, "payment_type": "acquiring"}
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    
    response = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["is_deposited"] is False
    assert data["external_id"] is None
    payment_id = data["id"]
    
    # Эмулируем работу фонового воркера
    client.post("/system/process-outbox")
    
    order_resp = client.get(f"/orders/{test_order_id}")
    updated_payment = next(p for p in order_resp.json()["payments"] if p["id"] == payment_id)
    assert updated_payment["external_id"] is not None

import json
import hmac
import hashlib
from unittest.mock import patch

def test_webhook_valid_signature(client, test_order_id):
    # 1. Create payment
    payload = {"amount": {"amount": "500.00", "currency": "RUB"}, "payment_type": "acquiring"}
    headers1 = {"Idempotency-Key": str(uuid.uuid4())}
    payment_resp = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers1)
    payment_id = payment_resp.json()["id"]
    
    # 2. Process outbox to assign external_id
    client.post("/system/process-outbox")
    
    # Get external_id
    order_resp = client.get(f"/orders/{test_order_id}")
    updated_payment = next(p for p in order_resp.json()["payments"] if p["id"] == payment_id)
    external_id = updated_payment["external_id"]
    assert external_id is not None
    
    # 3. Send webhook
    webhook_payload = {
        "bank_payment_id": external_id,
        "status": "SUCCESS"
    }
    payload_bytes = json.dumps(webhook_payload).encode()
    signature = hmac.new(
        b"super_secret_key",
        payload_bytes,
        hashlib.sha256
    ).hexdigest()
    
    headers = {
        "X-Signature": signature,
        "Content-Type": "application/json"
    }
    
    with patch("src.presentation.api.get_uow", side_effect=override_get_uow):
        webhook_resp = client.post("/webhooks/bank", content=payload_bytes, headers=headers)
        assert webhook_resp.status_code == 200
        assert webhook_resp.json() == {"status": "accepted"}
        
    # 4. Check payment status
    order_resp2 = client.get(f"/orders/{test_order_id}")
    updated_payment2 = next(p for p in order_resp2.json()["payments"] if p["id"] == payment_id)
    assert updated_payment2["is_deposited"] is True

def test_webhook_invalid_signature(client):
    webhook_payload = {
        "bank_payment_id": "some_id",
        "status": "SUCCESS"
    }
    payload_bytes = json.dumps(webhook_payload).encode()
    
    headers = {
        "X-Signature": "invalid_signature",
        "Content-Type": "application/json"
    }
    
    webhook_resp = client.post("/webhooks/bank", content=payload_bytes, headers=headers)
    assert webhook_resp.status_code == 400
    assert webhook_resp.json()["detail"] == "Invalid signature"

def test_webhook_invalid_json(client):
    payload_bytes = b"invalid json"
    signature = hmac.new(
        b"super_secret_key",
        payload_bytes,
        hashlib.sha256
    ).hexdigest()
    
    headers = {
        "X-Signature": signature,
        "Content-Type": "application/json"
    }
    
    webhook_resp = client.post("/webhooks/bank", content=payload_bytes, headers=headers)
    assert webhook_resp.status_code == 400
    assert webhook_resp.json()["detail"] == "Invalid JSON"

def test_refund_payment(client, test_order_id):
    # 1. Create cash payment (it gets deposited immediately)
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "cash"}
    headers1 = {"Idempotency-Key": str(uuid.uuid4())}
    payment_resp = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers1)
    payment_id = payment_resp.json()["id"]
    
    # 2. Refund it
    headers2 = {"Idempotency-Key": str(uuid.uuid4())}
    refund_resp = client.post(f"/orders/{test_order_id}/payments/{payment_id}/refund", headers=headers2)
    assert refund_resp.status_code == 200
    assert refund_resp.json()["is_deposited"] is False
import pytest
import uuid
from decimal import Decimal
from unittest.mock import patch

from src.domain.models import PaymentType, PaymentError, ConcurrencyError

def test_get_order_not_found(client):
    response = client.get(f"/orders/{uuid.uuid4()}")
    assert response.status_code == 404
    assert response.json()["detail"] == "Заказ не найден"

def test_create_payment_order_not_found(client):
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "cash"}
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    response = client.post(f"/orders/{uuid.uuid4()}/payments", json=payload, headers=headers)
    assert response.status_code == 404
    assert "не найден" in response.json()["detail"]

def test_create_payment_payment_error(client, test_order_id):
    # Pay fully
    payload = {"amount": {"amount": "1000.00", "currency": "RUB"}, "payment_type": "cash"}
    headers1 = {"Idempotency-Key": str(uuid.uuid4())}
    client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers1)
    
    # Try to pay again
    headers2 = {"Idempotency-Key": str(uuid.uuid4())}
    response = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers2)
    assert response.status_code == 400
    assert response.json()["detail"] == PaymentError.ERR_OVERPAYMENT

def test_create_payment_concurrency_error(client, test_order_id):
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "cash"}
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    
    with patch("src.application.use_cases.PaymentUseCase.create_payment", side_effect=ConcurrencyError("Race condition")):
        response = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers)
        assert response.status_code == 409
        assert response.json()["detail"] == "Race condition"

def test_refund_payment_not_found(client, test_order_id):
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    response = client.post(f"/orders/{test_order_id}/payments/{uuid.uuid4()}/refund", headers=headers)
    assert response.status_code == 404
    assert "не найден" in response.json()["detail"]

def test_refund_payment_payment_error(client, test_order_id):
    # Create acquiring payment (not deposited yet)
    payload = {"amount": {"amount": "300.00", "currency": "RUB"}, "payment_type": "acquiring"}
    headers1 = {"Idempotency-Key": str(uuid.uuid4())}
    payment_resp = client.post(f"/orders/{test_order_id}/payments", json=payload, headers=headers1)
    payment_id = payment_resp.json()["id"]
    
    # Try to refund
    headers2 = {"Idempotency-Key": str(uuid.uuid4())}
    response = client.post(f"/orders/{test_order_id}/payments/{payment_id}/refund", headers=headers2)
    assert response.status_code == 400
    assert response.json()["detail"] == PaymentError.ERR_ALREADY_REFUNDED

def test_refund_payment_concurrency_error(client, test_order_id):
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    with patch("src.application.use_cases.PaymentUseCase.refund_payment", side_effect=ConcurrencyError("Race condition")):
        response = client.post(f"/orders/{test_order_id}/payments/{uuid.uuid4()}/refund", headers=headers)
        assert response.status_code == 409
        assert response.json()["detail"] == "Race condition"

def test_sync_payment_not_found(client, test_order_id):
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    response = client.post(f"/orders/{test_order_id}/payments/{uuid.uuid4()}/sync", headers=headers)
    assert response.status_code == 404
    assert "не найден" in response.json()["detail"]

def test_sync_payment_payment_error(client, test_order_id):
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    with patch("src.application.use_cases.PaymentUseCase.sync_payment", side_effect=PaymentError("Bank error")):
        response = client.post(f"/orders/{test_order_id}/payments/{uuid.uuid4()}/sync", headers=headers)
        assert response.status_code == 400
        assert response.json()["detail"] == "Bank error"

def test_sync_payment_concurrency_error(client, test_order_id):
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    with patch("src.application.use_cases.PaymentUseCase.sync_payment", side_effect=ConcurrencyError("Race condition")):
        response = client.post(f"/orders/{test_order_id}/payments/{uuid.uuid4()}/sync", headers=headers)
        assert response.status_code == 409
        assert response.json()["detail"] == "Race condition"
