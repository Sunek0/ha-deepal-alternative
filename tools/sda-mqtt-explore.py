"""Explore how much telemetry the S05 T-Box will hand over over MQTT.

One session: dumps the redacted MQTT configuration (topics the car declares),
then publishes several read-only condition variants on ``properties/get/req``
and records every decrypted service, not only the ones the SDK maps. Finally it
listens for unsolicited events. It never sends a control command.
"""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deepal_sdk"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deepal.mqtt import (
    aes_cbc_decrypt,
    aes_cbc_encrypt,
    build_publish_packet,
    iso_now,
    new_request_id,
    parse_publish,
    read_packet_with_keepalive,
)
from deepal_session import open_session

SECRET_KEYS = {
    "token",
    "accesstoken",
    "refreshtoken",
    "password",
    "secretkey",
    "secret",
    "privatekey",
    "authorization",
}


def redact(value):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k.lower().replace("_", "") in SECRET_KEYS:
                out[k] = "***"
            elif k in {"vin", "plate", "licensePlate", "carId"} and isinstance(v, str):
                out[k] = v[:4] + "***" if len(v) > 4 else "***"
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def variant_payload(device_did, login_did, secret_key, basic_info, services):
    req_id = new_request_id(device_did)
    identifiers = dict(basic_info)
    identifiers.setdefault("ruid", login_did)
    return req_id, {
        "did": device_did,
        "r": req_id,
        "v": "v1.0.0",
        "mt": "properties",
        "e": 1,
        "z": "gzip",
        "tf": 0,
        "dt": iso_now(),
        "b": {k: v for k, v in identifiers.items() if v is not None},
        "sers": aes_cbc_encrypt(services, secret_key, req_id),
    }


async def main() -> int:
    country = os.environ.get("DEEPAL_COUNTRY", "ES")
    environment = os.environ.get("DEEPAL_ENV", "release_eu")
    listen = float(os.environ.get("LISTEN_SECONDS", "60"))

    async with open_session(country=country, environment=environment) as client:
        print("session ok")

        vehicles = await client.get_vehicles()
        vehicle = vehicles[0]
        vid = vehicle.car_id
        print(f"vehicle car_id={vid[:6]}***")

        config = await client.get_mqtt_config(vid)
        print("\n===== MQTT config (redacted) =====")
        print(json.dumps(redact(config), indent=2, ensure_ascii=False)[:12000])

        token = await client.get_mqtt_token()
        (
            reader,
            writer,
            resolved,
            basic_info,
            secret_key,
            _plan,
        ) = await client._open_s05_mqtt(config, token, vehicle_id=vid)
        if not secret_key:
            print("no secretKey; aborting")
            await client._close_s05_mqtt(writer, vehicle_id=vid)
            return 1

        print("\n===== topics =====")
        print(
            json.dumps(
                {
                    "login_publish": resolved.login_publish,
                    "login_subscribe": resolved.login_subscribe,
                    "properties_publish": resolved.properties_publish,
                    "properties_set_publish": resolved.properties_set_publish,
                    "event_subscribe": resolved.event_subscribe,
                    "subscriptions": list(resolved.subscriptions),
                },
                indent=2,
            )
        )
        print(f"basic info keys: {sorted(basic_info)}")

        variants = [
            ("legacy0", [{"service_code": "car_condition", "params": {"fetchPropertyType": 0}}]),
            ("legacy1", [{"service_code": "car_condition", "params": {"fetchPropertyType": 1}}]),
            ("legacy2", [{"service_code": "car_condition", "params": {"fetchPropertyType": 2}}]),
            ("legacy-empty", [{"service_code": "car_condition", "params": {}}]),
            (
                "Get_CarCondition",
                [{"service_code": "CarCondition", "command_code": "Get_CarCondition", "params": {"ConditionQueryType": 0}}],
            ),
            (
                "Get_CarCondition-noparams",
                [{"service_code": "CarCondition", "command_code": "Get_CarCondition", "params": {}}],
            ),
        ]

        device_did = resolved.device_did
        login_did = resolved.login_did or device_did
        loop = asyncio.get_running_loop()
        pending: dict[str, str] = {}
        captured: list[dict] = []
        merged: dict[str, dict] = {}

        def record(label, topic, payload, items):
            for item in items:
                if not isinstance(item, dict):
                    continue
                params = item.get("params") if isinstance(item.get("params"), dict) else {}
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                service = str(item.get("service_code"))
                captured.append(
                    {
                        "label": label,
                        "topic": topic,
                        "service": service,
                        "code": item.get("code"),
                        "success": item.get("success"),
                        "params": params,
                        "data": data,
                    }
                )
                bucket = merged.setdefault(service, {})
                bucket.update(params)
                bucket.update(data)

        async def drain(wait: float) -> None:
            deadline = loop.time() + wait
            while loop.time() < deadline:
                try:
                    first, body = await read_packet_with_keepalive(
                        reader,
                        writer,
                        max(0.05, deadline - loop.time()),
                        client.mqtt_keepalive,
                    )
                except asyncio.TimeoutError:
                    return
                if first >> 4 != 3:
                    continue
                try:
                    topic, payload, packet_id = parse_publish(first, body)
                except ValueError:
                    continue
                if packet_id is not None:
                    from deepal.mqtt import build_puback_packet

                    writer.write(build_puback_packet(packet_id))
                    await writer.drain()
                req_id = payload.get("r")
                label = pending.get(str(req_id), "?")
                items = []
                for field in ("rs", "sers"):
                    enc = payload.get(field)
                    if isinstance(enc, str) and enc:
                        try:
                            items.extend(aes_cbc_decrypt(enc, secret_key, req_id))
                        except Exception:
                            pass
                print(f"\n--- {label} <- {topic} r={str(req_id)[:8]}***")
                record(label, topic, payload, items)
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    params = item.get("params") or {}
                    data = item.get("data") or {}
                    keys = sorted(set(params) | set(data)) if isinstance(params, dict) and isinstance(data, dict) else []
                    print(
                        "  service={} code={} success={} keys={} {}".format(
                            item.get("service_code"),
                            item.get("code"),
                            item.get("success"),
                            len(keys),
                            ",".join(keys),
                        )
                    )
                if not items:
                    print(f"  (not decrypted) fields={sorted(payload)}")

        for label, services in variants:
            req_id, payload = variant_payload(
                device_did, login_did, secret_key, basic_info, services
            )
            pending[req_id] = label
            writer.write(build_publish_packet(resolved.properties_publish, payload))
            await writer.drain()
            print(f"\n>>> {label} published")
            await drain(12.0)

        print(f"\n>>> listening {listen:.0f}s for unsolicited events (touch a door/window now)")
        await drain(listen)

        await client._close_s05_mqtt(writer, vehicle_id=vid)

    all_keys = sorted({k for bucket in merged.values() for k in bucket})
    print("\n===== merged services =====")
    for service, bucket in sorted(merged.items()):
        print(f"  {service}: {len(bucket)} keys")
    print(f"  TOTAL unique keys: {len(all_keys)}")

    out_file = Path(os.environ.get("OUT_FILE", "sensor-full-dump.json"))
    out_file.write_text(
        json.dumps(
            {
                "captured_at": iso_now(),
                "unique_keys": all_keys,
                "merged": merged,
                "responses": captured,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    print(f"full dump written to {out_file.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
