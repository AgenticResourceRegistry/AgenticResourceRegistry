# SPDX-FileCopyrightText: 2026 Piyush Upadhyay <97323907+piyushupadhyay2603@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0

"""Edge cases for ``services/config_validator.py``.

Covers cases not already in ``test_enterprise.py`` or ``test_saml_scim_integration.py``:

* partial OAuth configuration when SSO is required
* SAML checks combined with other issues, and ACS URL schemes
* empty and default frontend URLs
* the async validator, which has no direct tests yet
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

GOOD_SECRET = "a-proper-random-secret-key-value"
DEFAULT_SECRET = "change-me-to-a-random-string"

HEALTHY = {
    "deployment.sso_only": "false",
    "deployment.frontend_url": "https://app.example.com",
    "oauth.client_id": "client-id",
    "oauth.client_secret": "client-secret",
    "oauth.server_metadata_url": "https://idp.example.com/.well-known/openid-configuration",
    "saml.idp_entity_id": "",
    "saml.idp_sso_url": "",
    "saml.idp_x509_cert": "",
    "saml.sp_key_encryption_password": "",
    "saml.sp_acs_url": "",
}

SAML_COMPLETE = {
    "saml.idp_entity_id": "https://idp.example.com/entity",
    "saml.idp_sso_url": "https://idp.example.com/sso",
    "saml.idp_x509_cert": "fake-certificate",
    "saml.sp_key_encryption_password": "strong-password",
    "saml.sp_acs_url": "https://app.example.com/api/v1/sso/saml/acs",
}


def _settings(secret: str = GOOD_SECRET) -> MagicMock:
    settings = MagicMock()
    settings.SECRET_KEY = secret
    return settings


def _sync_ds(**overrides: str) -> MagicMock:
    values = {**HEALTHY, **overrides}
    ds = MagicMock()
    ds.get_sync.side_effect = lambda key, *args, **kwargs: values.get(key, "")
    ds.get_sync_bool.side_effect = lambda key, *args, **kwargs: values.get(key, "").lower() in ("true", "1")
    return ds


def _async_ds(**overrides: str) -> MagicMock:
    values = {**HEALTHY, **overrides}
    ds = MagicMock()
    ds.get = AsyncMock(side_effect=lambda key, *args, **kwargs: values.get(key, ""))
    return ds


def _validate(settings=None, **overrides: str) -> list[str]:
    from services.config_validator import validate_runtime_config

    with patch("services.config_validator.ds", _sync_ds(**overrides)):
        return validate_runtime_config(settings or _settings())


async def _validate_async(settings=None, **overrides: str) -> list[str]:
    from services.config_validator import validate_runtime_config_async

    with patch("services.config_validator.ds", _async_ds(**overrides)):
        return await validate_runtime_config_async(settings or _settings())


class TestPartialOAuthConfig:
    def test_only_the_missing_oauth_setting_is_reported(self) -> None:
        issues = _validate(**{"deployment.sso_only": "true", "oauth.client_secret": ""})

        assert issues == ["oauth.client_secret is not set (required when sso_only=true)"]


class TestSamlEdgeCases:
    def test_every_missing_saml_setting_is_reported_together(self) -> None:
        issues = _validate(
            **{
                "saml.idp_entity_id": "https://idp.example.com/entity",
                "saml.idp_sso_url": "https://idp.example.com/sso",
                "saml.sp_acs_url": "http://app.example.com/acs",
            }
        )

        assert issues == [
            "saml.idp_x509_cert is not set (required when SAML IdP is configured)",
            "saml.sp_key_encryption_password is not set (required when SAML IdP is configured)",
            "saml.sp_acs_url should use HTTPS for production deployments",
        ]

    @pytest.mark.parametrize(
        "acs_url", ["HTTP://app.example.com/acs", "ftp://app.example.com/acs", "app.example.com/acs"]
    )
    def test_non_https_acs_urls_are_reported(self, acs_url) -> None:
        issues = _validate(**{**SAML_COMPLETE, "saml.sp_acs_url": acs_url})

        assert issues == ["saml.sp_acs_url should use HTTPS for production deployments"]

    def test_acs_url_is_not_checked_when_saml_is_incomplete(self) -> None:
        issues = _validate(
            **{"saml.idp_entity_id": "https://idp.example.com/entity", "saml.sp_acs_url": "http://insecure/acs"}
        )

        assert issues == ["saml.idp_sso_url is not set (required when saml.idp_entity_id is configured)"]

    def test_empty_acs_url_is_not_reported(self) -> None:
        issues = _validate(**{**SAML_COMPLETE, "saml.sp_acs_url": ""})

        assert issues == []


class TestFrontendUrl:
    def test_empty_frontend_url_is_reported(self) -> None:
        issues = _validate(**{"deployment.frontend_url": ""})

        assert issues == ["deployment.frontend_url is localhost or empty"]

    @pytest.mark.asyncio
    async def test_async_validator_reports_the_default_localhost_url(self) -> None:
        issues = await _validate_async(**{"deployment.frontend_url": "http://localhost:3000"})

        assert issues == ["deployment.frontend_url is localhost or empty"]

    def test_issues_from_every_section_are_reported_in_order(self) -> None:
        issues = _validate(
            _settings(DEFAULT_SECRET),
            **{
                "deployment.sso_only": "true",
                "oauth.client_id": "",
                "saml.idp_sso_url": "https://idp.example.com/sso",
                "deployment.frontend_url": "",
            },
        )

        assert issues == [
            "SECRET_KEY is using default value",
            "oauth.client_id is not set (required when sso_only=true)",
            "saml.idp_entity_id is not set (required when saml.idp_sso_url is configured)",
            "deployment.frontend_url is localhost or empty",
        ]


class TestAsyncValidator:
    @pytest.mark.asyncio
    async def test_healthy_config_returns_no_issues(self) -> None:
        assert await _validate_async() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "Yes"])
    async def test_sso_only_accepts_truthy_spellings(self, value) -> None:
        issues = await _validate_async(**{"deployment.sso_only": value, "oauth.client_id": ""})

        assert issues == ["oauth.client_id is not set (required when sso_only=true)"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["false", "0", "no", ""])
    async def test_sso_only_falsy_spellings_skip_oauth_checks(self, value) -> None:
        issues = await _validate_async(**{"deployment.sso_only": value, "oauth.client_id": ""})

        assert issues == []

    @pytest.mark.asyncio
    async def test_async_and_sync_validators_agree(self) -> None:
        overrides = {
            "deployment.sso_only": "true",
            "oauth.server_metadata_url": "",
            **SAML_COMPLETE,
            "saml.idp_x509_cert": "",
            "deployment.frontend_url": "http://localhost:3000",
        }

        sync_issues = _validate(_settings(DEFAULT_SECRET), **overrides)
        async_issues = await _validate_async(_settings(DEFAULT_SECRET), **overrides)

        assert async_issues == sync_issues
        assert len(async_issues) == 4
