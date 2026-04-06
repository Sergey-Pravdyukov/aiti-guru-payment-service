import pytest
import uuid
import datetime
from decimal import Decimal
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.infrastructure.db_adapter import (
    Base, SqlAlchemyOrderRepository, SqlAlchemyOutboxRepository, SqlAlchemyUnitOfWork,
    OrderModel, PaymentModel, OutboxModel
)
from src.domain.models import Order, Money, PaymentType, PaymentFactory, ConcurrencyError
from src.application.interfaces import OutboxMessage

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)

def test_order_repository_get_by_payment_external_id_not_found():
    session = TestingSessionLocal()
    repo = SqlAlchemyOrderRepository(session)
    assert repo.get_by_payment_external_id("non_existent") is None

def test_order_repository_concurrency_error():
    session = TestingSessionLocal()
    repo = SqlAlchemyOrderRepository(session)
    
    order = Order(amount=Money(Decimal("100.00")))
    repo.save(order)
    session.commit()
    
    # Simulate concurrent modification
    order.version = 2
    with pytest.raises(ConcurrencyError, match="Состояние гонки"):
        repo.save(order)

def test_outbox_repository_mark_failed():
    session = TestingSessionLocal()
    repo = SqlAlchemyOutboxRepository(session)
    
    msg = OutboxMessage(
        id=uuid.uuid4(),
        event_type="TestEvent",
        payload="{}",
        created_at=datetime.datetime.now(datetime.timezone.utc)
    )
    repo.save(msg)
    session.commit()
    
    repo.mark_failed(msg.id, "Some error")
    session.commit()
    
    model = session.query(OutboxModel).filter_by(id=str(msg.id)).first()
    assert model.error_count == 1
    assert model.last_error == "Some error"

def test_uow_commit_stale_data_error():
    from sqlalchemy.orm.exc import StaleDataError
    from unittest.mock import patch
    
    uow = SqlAlchemyUnitOfWork(TestingSessionLocal)
    with uow:
        with patch.object(uow.session, "commit", side_effect=StaleDataError("Concurrent update")):
            with pytest.raises(ConcurrencyError, match="Состояние гонки"):
                uow.commit()

def test_uow_commit_general_exception():
    from unittest.mock import patch
    
    uow = SqlAlchemyUnitOfWork(TestingSessionLocal)
    with uow:
        with patch.object(uow.session, "commit", side_effect=Exception("DB error")):
            with pytest.raises(Exception, match="DB error"):
                uow.commit()

def test_uow_rollback():
    uow = SqlAlchemyUnitOfWork(TestingSessionLocal)
    with uow:
        order = Order(amount=Money(Decimal("100.00")))
        uow.orders.save(order)
        uow.rollback()
        
    session = TestingSessionLocal()
    assert session.query(OrderModel).count() == 0
