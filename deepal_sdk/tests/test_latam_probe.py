"""Tests for the LatAm diagnostic probe helpers.

The probe lives under ``tools/latam-probe`` (published to the GitHub mirror) and
is not part of the SDK package, so it is loaded by path. The tests cover the
pieces that decide what reaches the redacted report: identifier masking,
presence flags, gateway-code extraction and the ``getConnConf`` summary.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from deepal.exceptions import DeepalSessionInvalidated

ROOT = Path(__file__).resolve().parents[2]
_PROBE_PATH = ROOT / "tools" / "latam-probe" / "probe.py"


def _load_probe():
    spec = importlib.util.spec_from_file_location("latam_probe", _PROBE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


probe = _load_probe()


def test_mask_topic_masks_login_and_device_dids():
    probe.register_sensitive_ids("user-1", "device-1")
    login = probe.mask_topic("$vdp/user-1/loginout/req")
    properties = probe.mask_topic("$vdp/device-1/properties/report")

    assert login.startswith("$vdp/<did:")
    assert login.endswith("/loginout/req")
    assert "user-1" not in login
    assert properties.startswith("$vdp/<did:")
    assert "device-1" not in properties


def test_redact_keeps_presence_flags_and_masks_secrets():
    probe.register_sensitive_ids("car-1", "vin-1")
    safe = probe.redact(
        {
            "access_token_present": True,
            "user_id_present": False,
            "carId": "car-1",
            "vin": "vin-1",
            "authToken": "secret-token",
            "lat": 1.2,
            "soc": 55,
        }
    )

    assert safe["access_token_present"] is True
    assert safe["user_id_present"] is False
    assert safe["soc"] == 55
    assert safe["lat"] == "[redacted]"
    assert safe["carId"].startswith("<carId:")
    assert safe["vin"].startswith("<vin:")
    assert safe["authToken"].startswith("<authToken:")


def test_redact_does_not_double_mask_tags():
    safe = probe.redact({"login_topic": "$vdp/<did:c2579390>/loginout/req"})
    assert safe["login_topic"] == "$vdp/<did:c2579390>/loginout/req"


def test_error_summary_extracts_code_from_auth_exception():
    summary = probe._error_summary(
        DeepalSessionInvalidated(
            "Authentication failed: APIGW_-1_7_01_004 invalided token"
        )
    )

    assert summary["ok"] is False
    assert summary["error"] == "DeepalSessionInvalidated"
    assert summary["code"] == "APIGW_-1_7_01_004"


def test_conn_conf_summary_reads_broker_and_separates_dids():
    summary = probe._conn_conf_summary(
        {
            "mqttConnectionInfos": [
                {
                    "clusterName": "prod",
                    "clusterInfos": [
                        {
                            "authType": 0,
                            "brokerUrl": "ssl://rtm.mx.changanauto.link",
                            "brokerPort": "8883",
                        }
                    ],
                    "topicInfos": [
                        {
                            "msgType": "loginout",
                            "pubTopics": ["$vdp/user-1/loginout/req"],
                            "subTopics": ["$vdp/user-1/loginout/res"],
                        },
                        {
                            "msgType": "properties",
                            "pubTopics": ["$vdp/device-1/properties/get/req"],
                            "subTopics": ["$vdp/device-1/properties/report"],
                        },
                    ],
                }
            ]
        }
    )

    assert summary["ok"] is True
    assert summary["host"] == "rtm.mx.changanauto.link"
    assert summary["port"] == 8883
    assert summary["cluster_name"] == "prod"
    assert summary["auth_type"] == 0
    assert summary["msg_types"] == ["loginout", "properties"]
    assert summary["login_did_differs"] is True
    assert summary["login_topic"].startswith("$vdp/<did:")
    assert summary["properties_topic"].startswith("$vdp/<did:")
