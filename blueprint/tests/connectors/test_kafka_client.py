# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Amazon MSK IAM and OIDC settings shared by the Kafka input and output connectors."""

import base64
import os
import sys
import types
from urllib.parse import parse_qs, urlparse

import pytest

from attribution_blueprint.connectors.execution_contexts.kafka import _consumer_config
from attribution_blueprint.connectors.kafka_client import security_config
from attribution_blueprint.connectors.outputs.kafka import _build as build_output
from attribution_blueprint.exceptions import MCAError

MSK_IAM = {"security_protocol": "SASL_SSL", "sasl_mechanism": "AWS_MSK_IAM", "aws_region": "us-east-2"}


@pytest.fixture
def signer(monkeypatch):
    """Install a fake `aws_msk_iam_sasl_signer` that records each signing call."""
    calls = []

    class MSKAuthTokenProvider:
        @staticmethod
        def generate_auth_token(region):
            calls.append(("default", region))
            return "example-token", 1_800_000_000_000

    module = types.ModuleType("aws_msk_iam_sasl_signer")
    module.MSKAuthTokenProvider = MSKAuthTokenProvider
    monkeypatch.setitem(sys.modules, "aws_msk_iam_sasl_signer", module)
    return calls


def test_msk_iam_uses_oauthbearer_with_signed_tokens(signer):
    config = security_config({**MSK_IAM, "ssl_ca_location": "/example/ca.pem"}, "eca.kafka")

    assert config["security.protocol"] == "SASL_SSL"
    assert config["ssl.ca.location"] == "/example/ca.pem"
    assert config["sasl.mechanism"] == "OAUTHBEARER"
    assert "sasl.username" not in config
    assert "sasl.password" not in config
    assert config["oauth_cb"]("") == ("example-token", 1_800_000_000.0)
    assert config["oauth_cb"]("") == ("example-token", 1_800_000_000.0)
    assert signer == [("default", "us-east-2"), ("default", "us-east-2")]


@pytest.mark.parametrize(
    ("override", "message"),
    [
        *[({"aws_region": value}, "aws_region must be") for value in (None, "", " ", "us east-2", True, 123, [])],
        *[
            ({"security_protocol": value}, "requires security_protocol=SASL_SSL")
            for value in (None, "", "PLAINTEXT", "SSL", "SASL_PLAINTEXT")
        ],
    ],
)
def test_msk_iam_rejects_incomplete_settings(signer, override, message):
    with pytest.raises(MCAError, match=message):
        security_config({**MSK_IAM, **override}, "eca.kafka")


def test_msk_iam_requires_the_kafka_aws_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "aws_msk_iam_sasl_signer", None)
    with pytest.raises(MCAError, match=r"kafka-aws extra"):
        security_config(dict(MSK_IAM), "output.kafka")


def test_input_consumer_uses_msk_iam(signer):
    config = _consumer_config(
        {"bootstrap_servers": "broker:9098", "topic": "job-events", "group_id": "attribution", **MSK_IAM}
    )

    assert config["sasl.mechanism"] == "OAUTHBEARER"
    assert callable(config["oauth_cb"])


def test_output_producer_uses_msk_iam(signer, mocker):
    native = pytest.importorskip("confluent_kafka")
    factory = mocker.patch.object(native, "Producer")

    build_output({"bootstrap_servers": "broker:9098", "topic": "results", **MSK_IAM}, {})

    config = factory.call_args.args[0]
    assert config["sasl.mechanism"] == "OAUTHBEARER"
    assert config["oauth_cb"]("") == ("example-token", 1_800_000_000.0)


def test_msk_iam_rejects_omitted_security_protocol(signer):
    spec = {key: value for key, value in MSK_IAM.items() if key != "security_protocol"}
    with pytest.raises(MCAError, match="requires security_protocol=SASL_SSL"):
        security_config(spec, "eca.kafka")


def test_msk_iam_signing_failure_can_recover(signer, monkeypatch):
    provider = sys.modules["aws_msk_iam_sasl_signer"].MSKAuthTokenProvider
    callback = security_config(dict(MSK_IAM), "eca.kafka")["oauth_cb"]
    original = provider.generate_auth_token

    def fail(region):
        raise ValueError("synthetic credential failure")

    monkeypatch.setattr(provider, "generate_auth_token", fail)
    with pytest.raises(ValueError, match="synthetic credential failure"):
        callback("")
    monkeypatch.setattr(provider, "generate_auth_token", original)
    assert callback("") == ("example-token", 1_800_000_000.0)


def test_msk_iam_reads_rotated_credentials_file(tmp_path, monkeypatch):
    """Use the real optional signer with synthetic credentials and no AWS requests."""
    pytest.importorskip("aws_msk_iam_sasl_signer")
    for key in list(os.environ):
        if key.startswith("AWS_") or key == "BOTO_CONFIG":
            monkeypatch.delenv(key)
    credentials = tmp_path / "credentials"
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("BOTO_CONFIG", str(tmp_path / "boto"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    callback = security_config(dict(MSK_IAM), "eca.kafka")["oauth_cb"]

    for identity in ("EXAMPLE_FIRST", "EXAMPLE_SECOND"):
        credentials.write_text(
            f"[default]\naws_access_key_id = {identity}\naws_secret_access_key = synthetic-test-only\n"
        )
        token, expiry = callback("")
        signed_url = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        query = parse_qs(urlparse(signed_url).query)
        assert query["X-Amz-Credential"][0].split("/")[0] == identity
        assert expiry > 0


OAUTHBEARER = {
    "security_protocol": "SASL_SSL",
    "sasl_mechanism": "OAUTHBEARER",
    "sasl_oauthbearer_client_id_env": "EXAMPLE_KAFKA_CLIENT_ID",
    "sasl_oauthbearer_client_secret_env": "EXAMPLE_KAFKA_CLIENT_SECRET",
    "sasl_oauthbearer_token_endpoint_url": "https://idp.example.com/token",
}


@pytest.fixture
def oidc_env(monkeypatch):
    monkeypatch.setenv("EXAMPLE_KAFKA_CLIENT_ID", "example-client")
    monkeypatch.setenv("EXAMPLE_KAFKA_CLIENT_SECRET", "example-secret")
    monkeypatch.setenv("EXAMPLE_EMPTY", "")


def test_oauthbearer_uses_librdkafka_oidc(oidc_env):
    config = security_config(
        {**OAUTHBEARER, "sasl_oauthbearer_scope": "kafka", "https_ca_location": "/example/ca.pem"}, "eca.kafka"
    )

    assert config == {
        "security.protocol": "SASL_SSL",
        "sasl.mechanism": "OAUTHBEARER",
        "sasl.oauthbearer.method": "oidc",
        "sasl.oauthbearer.token.endpoint.url": "https://idp.example.com/token",
        "sasl.oauthbearer.client.id": "example-client",
        "sasl.oauthbearer.client.secret": "example-secret",
        "sasl.oauthbearer.scope": "kafka",
        "https.ca.location": "/example/ca.pem",
    }


def test_oauthbearer_omits_unset_optional_settings(oidc_env):
    config = security_config(dict(OAUTHBEARER), "eca.kafka")

    assert "sasl.oauthbearer.scope" not in config
    assert "https.ca.location" not in config
    assert "oauth_cb" not in config


@pytest.mark.parametrize(
    ("override", "message"),
    [
        *[
            ({"security_protocol": value}, "requires security_protocol=SASL_SSL")
            for value in (None, "", "PLAINTEXT", "SSL", "SASL_PLAINTEXT")
        ],
        *[
            ({"sasl_oauthbearer_token_endpoint_url": value}, "must be an https URL")
            for value in (
                None,
                "",
                "http://idp.example.com/token",
                "https://",
                "https://idp.example.com/a b",
                5,
                "https://[2001:db8::1/token",
                "https://idp.example.com:84433/token",
                "https://idp.example.com:port/token",
                "https://idp.example.com:0/token",
            )
        ],
        ({"sasl_oauthbearer_client_id_env": None}, "requires sasl_oauthbearer_client_id_env"),
        ({"sasl_oauthbearer_client_secret_env": ""}, "requires sasl_oauthbearer_client_secret_env"),
        ({"sasl_oauthbearer_client_secret_env": "EXAMPLE_UNSET"}, "references unset environment variable"),
        ({"sasl_oauthbearer_client_id_env": 123}, "must be an environment variable name"),
        ({"sasl_oauthbearer_client_id_env": "EXAMPLE_EMPTY"}, "references empty environment variable"),
        ({"sasl_oauthbearer_client_secret_env": "EXAMPLE_EMPTY"}, "references empty environment variable"),
        ({"sasl_oauthbearer_token_endpoint_url": "https://client@idp.example.com/token"}, "must not contain"),
        *[({"sasl_oauthbearer_scope": value}, "sasl_oauthbearer_scope must be") for value in ("", " ", ["kafka"], 5)],
        *[({"https_ca_location": value}, "https_ca_location must be") for value in ("", ["/ca.pem"], 5)],
    ],
)
def test_oauthbearer_rejects_incomplete_settings(oidc_env, override, message):
    with pytest.raises(MCAError, match=message):
        security_config({**OAUTHBEARER, **override}, "eca.kafka")


def test_input_consumer_uses_oauthbearer(oidc_env):
    config = _consumer_config(
        {"bootstrap_servers": "broker:9092", "topic": "job-events", "group_id": "attribution", **OAUTHBEARER}
    )

    assert config["sasl.oauthbearer.method"] == "oidc"
    assert config["sasl.oauthbearer.client.id"] == "example-client"


def test_output_producer_uses_oauthbearer(oidc_env, mocker):
    native = pytest.importorskip("confluent_kafka")
    factory = mocker.patch.object(native, "Producer")

    build_output({"bootstrap_servers": "broker:9092", "topic": "results", **OAUTHBEARER}, {})

    config = factory.call_args.args[0]
    assert config["sasl.oauthbearer.method"] == "oidc"
    assert config["sasl.oauthbearer.token.endpoint.url"] == "https://idp.example.com/token"


def test_native_clients_accept_oauthbearer_settings(oidc_env, tmp_path):
    """librdkafka rejects unknown properties when a client is built, before any connection."""
    native = pytest.importorskip("confluent_kafka")
    ca_bundle = tmp_path / "ca.pem"
    ca_bundle.write_text("")
    # Loopback endpoint and broker: a token request or connection attempt cannot leave the host.
    security = security_config(
        {
            **OAUTHBEARER,
            "sasl_oauthbearer_token_endpoint_url": "https://127.0.0.1:1/token",
            "https_ca_location": str(ca_bundle),
        },
        "eca.kafka",
    )
    unreachable = {"bootstrap.servers": "127.0.0.1:1"}

    native.Consumer({**unreachable, "group.id": "attribution", **security}).close()
    native.Producer({**unreachable, **security}).flush(0)


SCRAM = {
    "security_protocol": "SASL_SSL",
    "sasl_mechanism": "SCRAM-SHA-512",
    "sasl_username_env": "EXAMPLE_KAFKA_USER",
    "sasl_password_env": "EXAMPLE_EMPTY",
}


def test_sasl_rejects_non_string_environment_variable_name(oidc_env):
    with pytest.raises(MCAError, match="sasl_username_env must be an environment variable name"):
        security_config({**SCRAM, "sasl_username_env": 123}, "eca.kafka")


def test_sasl_keeps_accepting_an_empty_password(oidc_env, monkeypatch):
    monkeypatch.setenv("EXAMPLE_KAFKA_USER", "example-user")

    assert security_config(dict(SCRAM), "eca.kafka")["sasl.password"] == ""
