"""Listen to the live push stream of the S05 T-Box.

Opens one MQTT session (login + secretKey), subscribes to every topic the
configuration declares (``properties/report``, ``events/up``, ``msg/up``,
``strategy/res``, ``commands/res``) and records every message it decrypts. It
publishes nothing. Run it while opening a door, moving a window or turning a
light on: those actions are what the T-Box reports asynchronously.

    LISTEN_SECONDS=180 OUT_FILE=push.log .venv/bin/python tools/sda-mqtt-listen.py
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deepal_sdk"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deepal.mqtt import (
    aes_cbc_decrypt,
    build_puback_packet,
    iso_now,
    parse_publish,
    read_packet_with_keepalive,
)
from deepal_session import open_session


async def main() -> int:
    listen = float(os.environ.get("LISTEN_SECONDS", "180"))
    out_file = Path(os.environ.get("OUT_FILE", "push-listen.json"))

    async with open_session() as client:
        vehicles = await client.get_vehicles()
        vid = vehicles[0].car_id
        config = await client.get_mqtt_config(vid)
        token = await client.get_mqtt_token()
        (
            reader,
            writer,
            resolved,
            _basic_info,
            secret_key,
            _plan,
        ) = await client._open_s05_mqtt(config, token, vehicle_id=vid)
        if not secret_key:
            print("no secretKey; aborting", flush=True)
            await client._close_s05_mqtt(writer, vehicle_id=vid)
            return 1

        print("subscribed:", flush=True)
        for topic in resolved.subscriptions:
            print("  ", topic, flush=True)
        print(f"listening {listen:.0f}s — move something in the car", flush=True)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + listen
        messages: list[dict] = []
        merged: dict[str, dict] = {}

        while loop.time() < deadline:
            try:
                first, body = await read_packet_with_keepalive(
                    reader, writer, max(0.05, deadline - loop.time()), client.mqtt_keepalive
                )
            except asyncio.TimeoutError:
                break
            if first >> 4 != 3:
                continue
            try:
                topic, payload, packet_id = parse_publish(first, body)
            except ValueError:
                continue
            if packet_id is not None:
                writer.write(build_puback_packet(packet_id))
                await writer.drain()

            req_id = payload.get("r")
            items: list[dict] = []
            for field in ("rs", "sers"):
                enc = payload.get(field)
                if isinstance(enc, str) and enc:
                    try:
                        items.extend(aes_cbc_decrypt(enc, secret_key, str(req_id)))
                    except Exception:
                        pass

            stamp = time.strftime("%H:%M:%S")
            kind = topic.rsplit("/", 1)[-1]
            if not items:
                print(
                    f"[{stamp}] {kind} r={str(req_id)[:8]}*** (not decrypted, fields={sorted(payload)})",
                    flush=True,
                )
                messages.append(
                    {"at": stamp, "topic": kind, "request_id": str(req_id), "items": []}
                )
                continue

            record = {"at": stamp, "topic": kind, "request_id": str(req_id), "items": []}
            for item in items:
                if not isinstance(item, dict):
                    continue
                params = item.get("params") if isinstance(item.get("params"), dict) else {}
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                service = str(item.get("service_code"))
                merged.setdefault(service, {}).update(params)
                merged[service].update(data)
                record["items"].append(
                    {"service": service, "code": item.get("code"), "params": params, "data": data}
                )
                keys = sorted(set(params) | set(data))
                print(
                    f"[{stamp}] {kind} {service} keys={len(keys)}: "
                    + ", ".join(f"{k}={json.dumps((params | data)[k], ensure_ascii=False)}" for k in keys),
                    flush=True,
                )
            messages.append(record)

        await client._close_s05_mqtt(writer, vehicle_id=vid)

    out_file.write_text(
        json.dumps(
            {
                "captured_at": iso_now(),
                "messages": messages,
                "merged": merged,
                "unique_keys": sorted({k for b in merged.values() for k in b}),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    print(f"\nmessages={len(messages)} unique_keys={len({k for b in merged.values() for k in b})}")
    print(f"written to {out_file.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
