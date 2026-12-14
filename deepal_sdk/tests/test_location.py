"""Tests for the vehicle position helper."""

from types import SimpleNamespace

from deepal.location import apply_location, find_location


def test_finds_flat_and_nested_coordinates():
    assert find_location({"lat": 41.65, "lng": -0.89}) == (41.65, -0.89)
    assert find_location(
        {"location": {"Latitude": "41.65", "Longitude": "-0.89"}}
    ) == (41.65, -0.89)
    assert find_location({"data": {"position": {"lat": 41.65, "lon": -0.89}}}) == (
        41.65,
        -0.89,
    )


def test_pairs_coordinates_from_the_same_object():
    assert find_location({"a": {"lat": 41.65}, "b": {"lng": -0.89}}) is None
    assert find_location(
        {"a": {"lat": 41.65}, "b": {"lat": 41.0, "lng": -0.89}}
    ) == (41.0, -0.89)


def test_discards_invalid_coordinates():
    assert find_location({"lat": 0, "lng": 0}) is None
    assert find_location({"lat": 91, "lng": 10}) is None
    assert find_location({"lat": 10, "lng": 181}) is None
    assert find_location({"lat": "abc", "lng": 10}) is None
    assert find_location({"lat": 0, "lon": 0, "nested": {"lat": 41.0, "lng": -0.89}}) == (
        41.0,
        -0.89,
    )


def test_searches_sources_in_order():
    assert find_location({"no": "position"}, {"lat": 41.0, "lng": -0.89}) == (
        41.0,
        -0.89,
    )
    assert find_location({}, None, []) is None


def test_respects_the_depth_limit():
    root: dict = {}
    current = root
    for _ in range(8):
        child: dict = {}
        current["child"] = child
        current = child
    current["lat"] = 41.0
    current["lng"] = -0.89

    assert find_location(root) is None


REPORTED_AT = 1767323193
FIXED_AT = 1767323045


def _located(*sources, reported_at=REPORTED_AT):
    condition = SimpleNamespace(
        latitude=None,
        longitude=None,
        location_timestamp=None,
        last_updated_timestamp=reported_at,
    )
    apply_location(condition, *sources)
    position = (condition.latitude, condition.longitude)
    return position, condition.location_timestamp


def test_dates_the_position_with_the_fix_time_next_to_it():
    position = {"lat": 41.65, "lng": -0.89}

    for value in ("2026-01-02 03:04:05", FIXED_AT, FIXED_AT * 1000, str(FIXED_AT)):
        assert _located({**position, "gpsTime": value}) == (
            (41.65, -0.89),
            FIXED_AT,
        )


def test_falls_back_to_the_report_time_without_a_usable_fix_time():
    position = {"lat": 41.65, "lng": -0.89}

    for payload in (
        position,
        {**position, "gpsTime": None},
        {**position, "gpsTime": ""},
        {**position, "gpsTime": "soon"},
        # Another object's time does not date this position.
        {"a": position, "gpsTime": "2026-01-02 03:04:05"},
        # A clock days ahead would make every later fix look old.
        {**position, "gpsTime": "2035-01-01 00:00:00"},
    ):
        assert _located(payload) == ((41.65, -0.89), REPORTED_AT), payload


def test_ignores_coordinates_sent_before_the_receiver_has_a_fix():
    for value in ("2000-01-01 00:00:12", 0):
        placeholder = {"lat": 42.3167, "lng": -0.89, "gpsTime": value}
        assert _located(placeholder) == ((None, None), None)
        assert find_location(placeholder) is None
        # Another source can still have a real one.
        assert _located(placeholder, {"lat": 41.65, "lng": -0.89}) == (
            (41.65, -0.89),
            REPORTED_AT,
        )


def test_no_coordinates_leave_the_condition_untouched():
    assert _located({"gpsTime": "2026-01-02 03:04:05"}) == ((None, None), None)
