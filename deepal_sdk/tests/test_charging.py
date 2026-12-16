"""Tests for the charging-session tracker."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from custom_components.deepal.charging import (
    ChargingSessionManager,
    attributes,
    charging_flag,
    clean,
    update,
)

START = datetime(2026, 10, 13, 12, 0, 0, tzinfo=UTC)
START_STAMP = START.isoformat(timespec="seconds")


def _condition(charging_status, raw=None):
    return SimpleNamespace(
        battery=SimpleNamespace(charging_status=charging_status),
        mqtt_raw_data=raw,
    )


def test_charging_flag_reads_the_status():
    assert charging_flag(_condition("2")) is True
    assert charging_flag(_condition("0")) is False
    assert charging_flag(_condition(None)) is None


def test_charging_flag_only_counts_the_s05_charging_states():
    for status in ("0", "1", "2", "5", "8"):
        assert charging_flag(_condition(status, {"ChrgSts": int(status)})) is False
    for status in ("3", "4"):
        assert charging_flag(_condition(status, {"ChrgSts": int(status)})) is True


def test_charging_flag_is_off_while_waiting_for_the_scheduled_charge():
    assert charging_flag(_condition("8", {"ChrgSts": 8})) is False
    assert charging_flag(_condition("8", {"BattSoc": 50}), s05=True) is False


def test_charging_flag_is_unknown_for_an_unrecognized_s05_state():
    assert charging_flag(_condition("9", {"ChrgSts": 9})) is None


def test_charging_flag_keeps_the_non_s05_semantics():
    assert charging_flag(_condition("2", {"BcuChrgSts": 2})) is True
    assert charging_flag(_condition("2", None)) is True


def test_charging_flag_keeps_the_s05_semantics_for_a_retained_state():
    # A partial payload that omitted the charge group keeps the last S05 state
    # without the raw ChrgSts key; the model flag must keep the enum rule.
    for status in ("0", "1", "2", "5"):
        assert charging_flag(_condition(status, None), s05=True) is False
        assert charging_flag(_condition(status, {"BattSoc": 50}), s05=True) is False
    for status in ("3", "4"):
        assert charging_flag(_condition(status, None), s05=True) is True
    assert charging_flag(_condition("9", None), s05=True) is None


def test_charging_flag_only_counts_the_s07_charging_code():
    assert charging_flag(_condition("6"), s07=True) is True
    for status in ("0", "1"):
        assert charging_flag(_condition(status), s07=True) is False
    # An S05 charging state is not an S07 code.
    for status in ("2", "3", "4"):
        assert charging_flag(_condition(status), s07=True) is None


def test_charging_flag_explicit_non_s05_keeps_the_legacy_rule():
    assert charging_flag(_condition("2", {"ChrgSts": 2}), s05=False) is True
    assert charging_flag(_condition("0", {"ChrgSts": 0}), s05=False) is False


def test_session_starts_with_the_current_values():
    state, changed = update(None, True, 40, 210, START)

    assert changed is True
    assert state["current"] == {
        "start": START_STAMP,
        "start_level": 40,
        "start_range": 210,
    }


def test_late_values_fill_the_start():
    state, _ = update(None, True, None, None, START)
    state, changed = update(state, True, 42, 215, START + timedelta(minutes=1))

    assert changed is True
    assert state["current"]["start"] == START_STAMP
    assert state["current"]["start_level"] == 42
    assert state["current"]["start_range"] == 215


def test_unknown_values_stay_unknown():
    state, _ = update(None, True, None, None, START)

    assert state["current"]["start_level"] is None
    assert state["current"]["start_range"] is None
    assert attributes(state)["current_charge"] == {"start": START_STAMP}


def test_repeating_a_reading_changes_nothing():
    state, _ = update(None, True, 40, 210, START)
    same, changed = update(state, True, 40, 210, START + timedelta(seconds=30))

    assert changed is False
    assert same == state


def test_unknown_charging_leaves_the_state_alone():
    state, _ = update(None, True, 40, 210, START)
    same, changed = update(state, None, 40, 210, START + timedelta(minutes=1))

    assert changed is False
    assert same == state


def test_short_flap_is_discarded():
    state, _ = update(None, True, 40, 200, START)
    state, changed = update(state, False, 40, 200, START + timedelta(seconds=30))

    assert changed is True
    assert "current" not in state
    assert "last" not in state


def test_short_session_with_gain_is_kept():
    state, _ = update(None, True, 40, 200, START)
    state, _ = update(state, False, 41, 205, START + timedelta(seconds=30))

    assert state["last"]["end"] == (START + timedelta(seconds=30)).isoformat(
        timespec="seconds"
    )
    assert state["last"]["start_level"] == 40
    assert state["last"]["end_level"] == 41


def test_long_session_is_kept_without_gain():
    state, _ = update(None, True, 40, 200, START)
    state, _ = update(state, False, 40, 200, START + timedelta(minutes=5))

    assert state["last"]["start_level"] == 40
    assert state["last"]["end_level"] == 40


def test_waiting_for_the_scheduled_charge_does_not_start_a_session():
    flag = charging_flag(_condition("8", {"ChrgSts": 8}), s05=True)

    state, changed = update(None, flag, 32, 155, START)

    assert flag is False
    assert changed is False
    assert state == {}


def test_scheduled_charge_interruption_closes_the_session():
    started, _ = update(
        None,
        charging_flag(_condition("3", {"ChrgSts": 3}), s05=True),
        32,
        155,
        START,
    )
    state, changed = update(
        started,
        charging_flag(_condition("8", {"ChrgSts": 8}), s05=True),
        32,
        154,
        START + timedelta(minutes=50),
    )

    assert changed is True
    assert "current" not in state
    assert state["last"]["start_level"] == 32
    assert state["last"]["end_level"] == 32


def test_attributes_omit_unknown_fields():
    state, _ = update(None, True, 40, None, START)

    assert attributes(state)["current_charge"] == {
        "start": START_STAMP,
        "start_level": 40,
    }


def test_clean_discards_malformed_sessions():
    assert clean("not-a-mapping") == {}
    assert clean({"current": {"start": "not-a-date"}}) == {}
    assert clean({"last": {"start": START_STAMP, "start_level": 1}}) == {}

    kept = clean({"current": {"start": START_STAMP, "start_level": 40}})
    assert kept["current"]["start_level"] == 40


class _FakeStore:
    """Store double recording what the manager persists."""

    def __init__(self, raw=None) -> None:
        self.raw = raw
        self.saved: list[dict] = []
        self.deadlines: list[float] = []
        self.written: list[dict] = []
        self.removed = 0

    async def async_load(self):
        return self.raw

    def async_delay_save(self, data, delay):
        self.saved.append(data())
        self.deadlines.append(time.monotonic() + delay)

    async def async_save(self, data):
        self.written.append(data)

    async def async_remove(self):
        self.removed += 1


@pytest.mark.asyncio
async def test_manager_restores_sessions_from_the_store():
    stored = {
        "car-1": {
            "last": {
                "start": START_STAMP,
                "end": (START + timedelta(hours=1)).isoformat(timespec="seconds"),
                "start_level": 40,
                "end_level": 80,
                "start_range": 210,
                "end_range": 380,
            }
        }
    }
    manager = ChargingSessionManager(_FakeStore(stored))

    await manager.async_load()

    assert manager.attributes("car-1")["last_charge"]["end_level"] == 80
    assert manager.attributes("car-2") == {}


@pytest.mark.asyncio
async def test_manager_tolerates_a_broken_store():
    class _BrokenStore:
        async def async_load(self):
            raise RuntimeError("boom")

        def async_delay_save(self, data, delay):
            raise AssertionError("must not save")

        async def async_remove(self):
            raise AssertionError("must not be called")

    manager = ChargingSessionManager(_BrokenStore())

    await manager.async_load()

    assert manager.attributes("car-1") == {}


@pytest.mark.asyncio
async def test_manager_saves_only_when_a_session_changes():
    store = _FakeStore()
    manager = ChargingSessionManager(store)
    await manager.async_load()

    manager.apply("car-1", True, 40, 200, START)
    assert len(store.saved) == 1
    assert store.saved[0]["car-1"]["current"]["start_level"] == 40

    manager.apply("car-1", True, 40, 200, START + timedelta(seconds=30))
    assert len(store.saved) == 1


@pytest.mark.asyncio
async def test_manager_removes_the_store():
    store = _FakeStore({"car-1": {"current": {"start": START_STAMP}}})
    manager = ChargingSessionManager(store)
    await manager.async_load()

    await manager.async_remove()

    assert store.removed == 1
    assert manager.attributes("car-1") == {}


@pytest.mark.asyncio
async def test_manager_saves_on_a_fixed_deadline_while_changes_arrive():
    store = _FakeStore()
    manager = ChargingSessionManager(store)
    await manager.async_load()

    for car_id in ("car-1", "car-2", "car-3"):
        manager.apply(car_id, True, 40, 200, START)
        await asyncio.sleep(0.02)

    assert len(store.deadlines) == 3
    # Later changes do not push the pending write further away.
    assert max(store.deadlines) - min(store.deadlines) < 0.01


@pytest.mark.asyncio
async def test_manager_flush_writes_the_pending_save_and_closes():
    store = _FakeStore()
    manager = ChargingSessionManager(store)
    await manager.async_load()
    manager.apply("car-1", True, 40, 200, START)

    await manager.async_flush()

    assert store.written[-1]["car-1"]["current"]["start_level"] == 40
    manager.apply("car-1", True, 45, 190, START + timedelta(minutes=5))
    assert len(store.saved) == 1


@pytest.mark.asyncio
async def test_manager_flush_without_changes_writes_nothing():
    store = _FakeStore({"car-1": {"current": {"start": START_STAMP}}})
    manager = ChargingSessionManager(store)
    await manager.async_load()

    await manager.async_flush()

    assert store.written == []


@pytest.mark.asyncio
async def test_manager_does_not_save_after_removal():
    store = _FakeStore()
    manager = ChargingSessionManager(store)
    await manager.async_load()

    await manager.async_remove()
    manager.apply("car-1", True, 40, 200, START)

    assert store.saved == []
