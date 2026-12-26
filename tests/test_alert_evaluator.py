# SPDX-FileCopyrightText: 2026 Hari Srinivasan <harisrini21@gmail.com>
# SPDX-FileCopyrightText: 2026 Vishnu Muthiah <vishnu.muthiah04@gmail.com>
# SPDX-FileCopyrightText: 2026 Shaan Narendran <shaannaren06@gmail.com>
# SPDX-FileCopyrightText: 2026 Steelsector <2384424+Steelsector@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for alert evaluation engine, SSRF protection, and webhook delivery."""

import asyncio
import json
import threading
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest


class TestIsPrivateUrl:
    def test_localhost_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://localhost:8080/hook") is True

    def test_127_0_0_1_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://127.0.0.1:9000/callback") is True

    def test_10_x_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://10.0.0.5/hook") is True

    def test_172_16_x_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://172.16.0.1/webhook") is True

    def test_192_168_x_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://192.168.1.100:5000/alert") is True

    def test_ipv6_loopback_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://[::1]:8080/hook") is True

    def test_link_local_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://169.254.169.254/latest/meta-data/") is True

    def test_public_ip_is_not_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("http://8.8.8.8/webhook") is False

    def test_public_domain_is_not_private(self):
        from services.alert_evaluator import is_private_url

        with patch("services.ssrf_guard.socket.getaddrinfo") as mock_gai:
            mock_gai.return_value = [(2, 1, 6, "", ("93.184.216.34", 0))]
            assert is_private_url("https://example.com/webhook") is False

    def test_no_hostname_is_private(self):
        from services.alert_evaluator import is_private_url

        assert is_private_url("not-a-url") is True

    def test_dns_failure_is_private(self):
        from services.alert_evaluator import is_private_url

        with patch(
            "services.ssrf_guard.socket.getaddrinfo",
            side_effect=OSError("DNS failed"),
        ):
            assert is_private_url("http://nonexistent.invalid/hook") is True


class TestConditionMet:
    def test_above_met(self):
        from services.alert_evaluator import _condition_met

        assert _condition_met("above", 0.15, 0.10) is True

    def test_above_not_met(self):
        from services.alert_evaluator import _condition_met

        assert _condition_met("above", 0.05, 0.10) is False

    def test_below_met(self):
        from services.alert_evaluator import _condition_met

        assert _condition_met("below", 0.05, 0.10) is True

    def test_below_not_met(self):
        from services.alert_evaluator import _condition_met

        assert _condition_met("below", 0.15, 0.10) is False

    def test_unknown_condition(self):
        from services.alert_evaluator import _condition_met

        assert _condition_met("equal", 0.10, 0.10) is False


class TestQueryMetric:
    @pytest.mark.asyncio
    async def test_dispatches_error_rate(self):
        from services.alert_evaluator import _query_metric

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = "0.05\n"
        with patch(
            "services.alert_evaluator._query",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            result = await _query_metric("error_rate", "agent", "agent-1", 5)
        assert result == pytest.approx(0.05)

    @pytest.mark.asyncio
    async def test_dispatches_latency_p99(self):
        from services.alert_evaluator import _query_metric

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = "250.5\n"
        with patch(
            "services.alert_evaluator._query",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            result = await _query_metric("latency_p99", "mcp", "mcp-1", 5)
        assert result == pytest.approx(250.5)

    @pytest.mark.asyncio
    async def test_dispatches_token_usage(self):
        from services.alert_evaluator import _query_metric

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = "50000\n"
        with patch(
            "services.alert_evaluator._query",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            result = await _query_metric("token_usage", "all", "", 5)
        assert result == pytest.approx(50000.0)

    @pytest.mark.asyncio
    async def test_unknown_metric_returns_none(self):
        from services.alert_evaluator import _query_metric

        result = await _query_metric("unknown_metric", "all", "", 5)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_response_returns_none(self):
        from services.alert_evaluator import _query_metric

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.text = ""
        with patch(
            "services.alert_evaluator._query",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            result = await _query_metric("error_rate", "all", "", 5)
        assert result is None


class TestDeliverWebhook:
    @pytest.mark.asyncio
    async def test_successful_delivery(self):
        from services.alert_evaluator import _deliver_webhook_signed

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        with (
            patch("services.webhook_delivery.is_private_url", return_value=False),
            patch("services.webhook_delivery.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client
            code, err = await _deliver_webhook_signed(
                "https://example.com/hook", "secret123", {"test": True}, uuid.uuid4()
            )
        assert code == 200
        assert err is None

    @pytest.mark.asyncio
    async def test_ssrf_rejected(self):
        from services.alert_evaluator import _deliver_webhook_signed

        with patch("services.webhook_delivery.is_private_url", return_value=True):
            code, err = await _deliver_webhook_signed(
                "http://127.0.0.1/hook", "secret123", {"test": True}, uuid.uuid4()
            )
        assert code is None
        assert "SSRF" in err

    @pytest.mark.asyncio
    async def test_empty_secret_still_delivers(self):
        """Legacy rules with empty secret deliver without signing."""
        from services.alert_evaluator import _deliver_webhook_signed

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        with (
            patch("services.webhook_delivery.is_private_url", return_value=False),
            patch("services.webhook_delivery.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client
            code, err = await _deliver_webhook_signed("https://example.com/hook", "", {"test": True}, uuid.uuid4())
        assert code == 200
        assert err is None


class TestEvaluateAlerts:
    @pytest.mark.asyncio
    async def test_full_flow_fires_signed_alert_and_records_history(self):
        from models.alert import AlertRule
        from models.user import User, UserRole
        from services.alert_evaluator import evaluate_alerts
        from services.webhook_signer import verify_signature

        creator = User(id=uuid.uuid4(), role=UserRole.admin)
        rule = AlertRule(
            id=uuid.uuid4(),
            name="High Token Usage",
            metric="token_usage",
            threshold=1000,
            condition="above",
            target_type="agent",
            target_id="agent-1",
            webhook_url="https://example.test/webhook",
            webhook_secret="a" * 64,
            status="active",
            created_by=creator.id,
        )
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [rule]
        mock_db.execute.return_value = mock_result
        mock_db.get.return_value = creator
        mock_db.add = MagicMock()
        mock_session_ctx = AsyncMock()
        mock_session_ctx.__aenter__.return_value = mock_db

        requests = []

        def receive(request):
            requests.append(request)
            return httpx.Response(200)

        client = httpx.AsyncClient(transport=httpx.MockTransport(receive))
        with (
            patch("services.alert_evaluator.async_session", return_value=mock_session_ctx),
            patch("services.alert_evaluator._query_metric", new_callable=AsyncMock, return_value=1500.0),
            patch("services.ssrf_guard.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]),
            patch("services.webhook_delivery.httpx.AsyncClient", return_value=client),
            patch("services.webhook_delivery._delivery_buffer", []),
            patch("services.clickhouse._insert_webhook_deliveries", new_callable=AsyncMock) as insert_deliveries,
        ):
            await evaluate_alerts({})

        assert len(requests) == 1
        request = requests[0]
        assert request.method == "POST"
        assert str(request.url) == rule.webhook_url
        assert request.headers["Content-Type"] == "application/json"
        assert rule.last_triggered is not None
        payload = json.loads(request.content)
        assert payload == {
            "alert_rule_id": str(rule.id),
            "alert_name": rule.name,
            "metric": "token_usage",
            "metric_value": 1500.0,
            "threshold": 1000,
            "condition": "above",
            "target_type": "agent",
            "target_id": "agent-1",
            "fired_at": rule.last_triggered.isoformat(),
        }
        signature = request.headers["X-Observal-Signature"]
        assert signature.startswith("sha256=")
        timestamp = int(request.headers["X-Observal-Timestamp"])
        assert verify_signature(rule.webhook_secret, signature.removeprefix("sha256="), timestamp, request.content)
        event_id = request.headers["X-Observal-Event-Id"]
        assert uuid.UUID(event_id).version == 4

        mock_db.add.assert_called_once()
        history = mock_db.add.call_args.args[0]
        assert history.alert_rule_id == rule.id
        assert history.metric_value == 1500.0
        assert history.fired_at == rule.last_triggered
        assert history.delivery_status == "delivered"
        assert history.response_code == 200
        mock_db.commit.assert_awaited_once()
        insert_deliveries.assert_awaited_once()
        record = insert_deliveries.await_args.args[0][0]
        assert record["event_id"] == event_id
        assert record["alert_rule_id"] == str(rule.id)
        assert record["delivery_status"] == "delivered"

    @pytest.mark.asyncio
    async def test_condition_not_met_skips_webhook(self):
        from services.alert_evaluator import evaluate_alerts

        rule = MagicMock()
        rule.id = uuid.uuid4()
        rule.name = "Low Error Rate"
        rule.metric = "error_rate"
        rule.threshold = 0.50
        rule.condition = "above"
        rule.target_type = "all"
        rule.target_id = ""
        rule.webhook_url = "https://example.com/webhook"
        rule.status = "active"
        rule.last_triggered = None

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [rule]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.add = MagicMock()
        mock_db.commit = AsyncMock()
        mock_session_ctx = AsyncMock()
        mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_session_ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch(
                "services.alert_evaluator.async_session",
                return_value=mock_session_ctx,
            ),
            patch(
                "services.alert_evaluator.watchable_target_id",
                new_callable=AsyncMock,
                side_effect=lambda _db, _user, _type, target_id: target_id,
            ),
            patch(
                "services.alert_evaluator._query_metric",
                new_callable=AsyncMock,
                return_value=0.05,
            ),
            patch(
                "services.alert_evaluator._deliver_webhook_signed",
                new_callable=AsyncMock,
            ) as mock_deliver,
        ):
            await evaluate_alerts({})
        mock_deliver.assert_not_called()
        mock_db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_metric_none_skips_rule(self):
        from services.alert_evaluator import evaluate_alerts

        rule = MagicMock()
        rule.id = uuid.uuid4()
        rule.metric = "error_rate"
        rule.threshold = 0.10
        rule.condition = "above"
        rule.target_type = "all"
        rule.target_id = ""
        rule.webhook_url = "https://example.com/webhook"
        rule.status = "active"

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [rule]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.add = MagicMock()
        mock_db.commit = AsyncMock()
        mock_session_ctx = AsyncMock()
        mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_session_ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch(
                "services.alert_evaluator.async_session",
                return_value=mock_session_ctx,
            ),
            patch(
                "services.alert_evaluator.watchable_target_id",
                new_callable=AsyncMock,
                side_effect=lambda _db, _user, _type, target_id: target_id,
            ),
            patch(
                "services.alert_evaluator._query_metric",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await evaluate_alerts({})
        mock_db.add.assert_not_called()


class TestCreateAlert:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("webhook_url", "expected_status"),
        [("https://example.test/webhook", 201), ("http://127.0.0.1/webhook", 400)],
    )
    async def test_create_alert_validates_url_and_returns_created_rule(self, webhook_url, expected_status):
        from fastapi import FastAPI

        from api.deps import get_current_user, get_db
        from api.routes.alert import router
        from models.user import User, UserRole

        creator = User(id=uuid.uuid4(), role=UserRole.admin)
        rule_id = uuid.uuid4()
        mock_db = AsyncMock()
        mock_db.add = MagicMock()

        async def refresh(rule):
            rule.id = rule_id
            rule.created_at = datetime.now(UTC)
            rule.status = "active"

        mock_db.refresh.side_effect = refresh
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: creator
        app.dependency_overrides[get_db] = lambda: mock_db
        body = {
            "name": "High Token Usage",
            "metric": "token_usage",
            "threshold": 1000,
            "condition": "above",
            "webhook_url": webhook_url,
        }
        with patch("services.ssrf_guard.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post("/api/v1/alerts", json=body)

        assert response.status_code == expected_status
        if expected_status == 400:
            assert "private" in response.json()["detail"]
            mock_db.add.assert_not_called()
            mock_db.commit.assert_not_awaited()
            return

        mock_db.add.assert_called_once()
        rule = mock_db.add.call_args.args[0]
        mock_db.commit.assert_awaited_once()
        mock_db.refresh.assert_awaited_once_with(rule)
        assert rule.created_by == creator.id
        assert len(rule.webhook_secret) == 64
        result = response.json()
        assert result["id"] == str(rule_id)
        assert all(result[field] == value for field, value in body.items())
        assert result["status"] == "active"
        assert result["webhook_secret_last4"] == rule.webhook_secret[-4:]
        assert "webhook_secret" not in result


class TestAlertRouteSSRF:
    @pytest.mark.asyncio
    async def test_validate_webhook_url_rejects_private(self):
        from api.routes.alert import _validate_webhook_url

        with patch("api.routes.alert.is_private_url", return_value=True):
            with pytest.raises(Exception) as exc_info:
                await _validate_webhook_url("http://10.0.0.1/hook")
            assert exc_info.value.status_code == 400
            assert "private" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_validate_webhook_url_rejects_non_http(self):
        from api.routes.alert import _validate_webhook_url

        with pytest.raises(Exception) as exc_info:
            await _validate_webhook_url("ftp://example.com/hook")
        assert exc_info.value.status_code == 400
        assert "http" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_validate_webhook_url_allows_empty(self):
        from api.routes.alert import _validate_webhook_url

        await _validate_webhook_url("")

    @pytest.mark.asyncio
    async def test_validate_webhook_url_allows_public_https(self):
        from api.routes.alert import _validate_webhook_url

        with patch("api.routes.alert.is_private_url", return_value=False):
            await _validate_webhook_url("https://hooks.slack.com/services/T00/B00/xxx")

    @pytest.mark.asyncio
    async def test_slow_dns_does_not_block_event_loop(self):
        from api.routes.alert import _validate_webhook_url

        started = threading.Event()
        release = threading.Event()

        def slow_dns(_url):
            started.set()
            release.wait(timeout=5)
            return True

        with patch("api.routes.alert.is_private_url", side_effect=slow_dns):
            task = asyncio.create_task(_validate_webhook_url("https://example.com/hook"))
            try:
                # This timer cannot fire if the DNS lookup blocks the event loop.
                assert await asyncio.wait_for(asyncio.to_thread(started.wait, 2), timeout=3)
                await asyncio.wait_for(asyncio.sleep(0), timeout=1)
                assert not task.done()
            finally:
                release.set()
            with pytest.raises(Exception) as exc_info:
                await task
            assert exc_info.value.status_code == 400


class TestAlertHistorySchema:
    def test_schema_from_attributes(self):
        from schemas.alert import AlertHistoryResponse

        data = {
            "id": uuid.uuid4(),
            "alert_rule_id": uuid.uuid4(),
            "metric_value": 0.25,
            "threshold": 0.10,
            "condition": "above",
            "fired_at": datetime.now(UTC),
            "delivery_status": "delivered",
            "response_code": 200,
            "error": None,
            "created_at": datetime.now(UTC),
        }
        resp = AlertHistoryResponse(**data)
        assert resp.metric_value == 0.25
        assert resp.delivery_status == "delivered"
        assert resp.response_code == 200

    def test_schema_nullable_fields(self):
        from schemas.alert import AlertHistoryResponse

        data = {
            "id": uuid.uuid4(),
            "alert_rule_id": uuid.uuid4(),
            "metric_value": 500.0,
            "threshold": 1000.0,
            "condition": "below",
            "fired_at": datetime.now(UTC),
            "delivery_status": "failed",
            "response_code": None,
            "error": "connection refused",
            "created_at": datetime.now(UTC),
        }
        resp = AlertHistoryResponse(**data)
        assert resp.response_code is None
        assert resp.error == "connection refused"


class TestAlertRuleUpdateSchema:
    def test_status_only(self):
        from schemas.alert import AlertRuleUpdate

        update = AlertRuleUpdate(status="paused")
        assert update.status == "paused"
        assert update.webhook_url is None

    def test_webhook_url_only(self):
        from schemas.alert import AlertRuleUpdate

        update = AlertRuleUpdate(webhook_url="https://example.com/hook")
        assert update.status is None
        assert update.webhook_url == "https://example.com/hook"

    def test_both_fields(self):
        from schemas.alert import AlertRuleUpdate

        update = AlertRuleUpdate(status="active", webhook_url="https://example.com/hook")
        assert update.status == "active"
        assert update.webhook_url == "https://example.com/hook"


class TestAlertRuleCreateValidation:
    def test_valid_rule_accepted(self):
        from schemas.alert import AlertRuleCreate

        rule = AlertRuleCreate(name="ok", metric="token_usage", threshold=1.0, condition="below")
        assert rule.metric == "token_usage"
        assert rule.target_type == "all"

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"metric": "banana"},
            {"metric": "error_rate"},
            {"metric": "latency_p99"},
            {"condition": "sideways"},
            {"target_type": "galaxy"},
        ],
    )
    def test_unhandled_values_rejected(self, kwargs):
        from pydantic import ValidationError

        from schemas.alert import AlertRuleCreate

        fields = {"name": "bad", "metric": "token_usage", "threshold": 1.0, "condition": "above", **kwargs}
        with pytest.raises(ValidationError):
            AlertRuleCreate(**fields)


class TestAlertCooldown:
    @pytest.mark.asyncio
    async def test_recent_trigger_suppresses_refire(self):
        from datetime import UTC, datetime, timedelta

        from services.alert_evaluator import evaluate_alerts

        rule = MagicMock()
        rule.id = uuid.uuid4()
        rule.name = "Token Usage"
        rule.metric = "token_usage"
        rule.threshold = 100.0
        rule.condition = "above"
        rule.target_type = "all"
        rule.target_id = ""
        rule.webhook_url = "https://example.com/webhook"
        rule.status = "active"
        rule.last_triggered = datetime.now(UTC) - timedelta(minutes=1)

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [rule]
        mock_result = MagicMock()
        mock_result.scalars.return_value = mock_scalars
        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.add = MagicMock()
        mock_db.commit = AsyncMock()
        mock_session_ctx = AsyncMock()
        mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_db)
        mock_session_ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("services.alert_evaluator.async_session", return_value=mock_session_ctx),
            patch("services.alert_evaluator._query_metric", new_callable=AsyncMock, return_value=500.0),
            patch("services.alert_evaluator._deliver_webhook_signed", new_callable=AsyncMock) as mock_deliver,
        ):
            await evaluate_alerts({})
        mock_deliver.assert_not_called()
        mock_db.add.assert_not_called()
