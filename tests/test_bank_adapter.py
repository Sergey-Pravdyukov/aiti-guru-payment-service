import pytest
import json
import urllib.error
from unittest.mock import patch, MagicMock
from decimal import Decimal

from src.infrastructure.bank_adapter import HttpBankAPIClient, BankAPIError, bank_circuit_breaker
from src.domain.models import Money

@pytest.fixture(autouse=True)
def reset_circuit_breaker():
    bank_circuit_breaker.close()
    yield
    bank_circuit_breaker.close()

def test_acquiring_start_success():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = json.dumps({"bank_payment_id": "ext_123"}).encode()
    
    with patch("urllib.request.urlopen", return_value=mock_response) as mock_urlopen:
        ext_id = client.acquiring_start("order_1", Money(Decimal("100.00")))
        
        assert ext_id == "ext_123"
        mock_urlopen.assert_called_once()

def test_acquiring_start_error_response():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = json.dumps({"error": "Invalid amount"}).encode()
    
    with patch("urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(Exception):
            client.acquiring_start("order_1", Money(Decimal("100.00")))

def test_acquiring_start_network_error():
    client = HttpBankAPIClient()
    
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Network error")):
        with pytest.raises(Exception):
            client.acquiring_start("order_1", Money(Decimal("100.00")))

def test_acquiring_start_invalid_json():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = b"invalid json"
    
    with patch("urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(Exception):
            client.acquiring_start("order_1", Money(Decimal("100.00")))

def test_acquiring_check_success():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = json.dumps({"status": "SUCCESS"}).encode()
    
    with patch("urllib.request.urlopen", return_value=mock_response) as mock_urlopen:
        data = client.acquiring_check("ext_123")
        
        assert data == {"status": "SUCCESS"}
        mock_urlopen.assert_called_once()

def test_acquiring_check_error_response():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = json.dumps({"error": "Not found"}).encode()
    
    with patch("urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(Exception):
            client.acquiring_check("ext_123")

def test_acquiring_check_network_error():
    client = HttpBankAPIClient()
    
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Network error")):
        with pytest.raises(Exception):
            client.acquiring_check("ext_123")

def test_acquiring_check_invalid_json():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = b"invalid json"
    
    with patch("urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(Exception):
            client.acquiring_check("ext_123")

def test_acquiring_start_with_correlation_id():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = json.dumps({"bank_payment_id": "ext_123"}).encode()
    
    with patch("urllib.request.urlopen", return_value=mock_response) as mock_urlopen:
        with patch("src.infrastructure.bank_adapter.get_correlation_id", return_value="req_123"):
            ext_id = client.acquiring_start("order_1", Money(Decimal("100.00")))
            
            assert ext_id == "ext_123"
            req = mock_urlopen.call_args[0][0]
            assert req.headers.get("X-request-id") == "req_123"

def test_acquiring_check_with_correlation_id():
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = json.dumps({"status": "SUCCESS"}).encode()
    
    with patch("urllib.request.urlopen", return_value=mock_response) as mock_urlopen:
        with patch("src.infrastructure.bank_adapter.get_correlation_id", return_value="req_123"):
            data = client.acquiring_check("ext_123")
            
            assert data == {"status": "SUCCESS"}
            req = mock_urlopen.call_args[0][0]
            assert req.headers.get("X-request-id") == "req_123"
    client = HttpBankAPIClient()
    
    mock_response = MagicMock()
    mock_response.__enter__.return_value.read.return_value = b"invalid json"
    
    with patch("urllib.request.urlopen", return_value=mock_response):
        with pytest.raises(Exception):
            client.acquiring_check("ext_123")
