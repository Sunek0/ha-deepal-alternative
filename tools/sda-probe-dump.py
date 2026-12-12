"""Dump every raw signal the S05 exposes while it is in READY.

Reads the SDA REST condition (flat ~170 signals) and the MQTT condition
(params + variants) without printing any token.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deepal_sdk"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deepal.endpoints import INTL_SDA_GET_CAR_CONDITION
from deepal_session import open_session


def dump(title: str, data) -> None:
    print(f"\n===== {title} =====")
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


async def main() -> int:
    country = os.environ.get("DEEPAL_COUNTRY", "ES")
    environment = os.environ.get("DEEPAL_ENV", "release_eu")

    async with open_session(country=country, environment=environment) as client:
        print("session ok")

        vehicles = await client.get_vehicles()
        for v in vehicles:
            print(
                f"vehicle car_id={v.car_id[:8]}... protocol={getattr(v, 'protocol', None)}"
            )
        vehicle = vehicles[0]
        vid = vehicle.car_id

        # 1. REST SDA: the flat, complete signal list.
        try:
            raw = await client._request(
                INTL_SDA_GET_CAR_CONDITION,
                auth_required=True,
                base_url=client.sda_base_url,
                method="GET",
                query={"car_id": vid},
            )
            dump("REST SDA raw", raw)
            payload = raw
            for key in ("data", "params"):
                value = raw.get(key) if isinstance(raw, dict) else None
                if isinstance(value, dict) and value:
                    payload = value
            if isinstance(payload, dict):
                print(f"\nREST SDA flat signal count: {len(payload)}")
                dump("REST SDA signals (sorted)", dict(sorted(payload.items())))
        except Exception as exc:  # noqa: BLE001 - report, keep going
            print(f"REST SDA condition failed: {type(exc).__name__}: {exc}")

        # 2. MQTT condition request (Get_CarCondition), raw params and variants.
        try:
            condition = await client.s05_mqtt_condition(vid, sda=True)
            exchange = client.last_mqtt_exchange
            if exchange is not None:
                dump("MQTT source", exchange.source)
                dump("MQTT plan", exchange.plan.as_dict() if exchange.plan else None)
                dump("MQTT variants", exchange.variants)
                dump("MQTT raw params", dict(sorted(exchange.params.items())))
                print(f"\nMQTT param count: {len(exchange.params)}")
            else:
                print("MQTT condition returned but no exchange was recorded")
            dump("Normalized condition", condition.model_dump())
        except Exception as exc:  # noqa: BLE001
            print(f"MQTT SDA condition failed: {type(exc).__name__}: {exc}")

        # 3. Passive broker window: any unsolicited push while READY.
        try:
            session = await client.open_sda_session(vid, seconds=45.0, login=False)
            dump("MQTT passive session subscriptions", session.subscriptions)
            dump("MQTT passive session messages", session.messages)
        except Exception as exc:  # noqa: BLE001
            print(f"Passive MQTT session failed: {type(exc).__name__}: {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
