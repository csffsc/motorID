from sbs1 import (
    AircraftState,
    apply_update,
    bearing_deg,
    haversine_km,
    in_geofence,
    is_approaching,
    parse_sbs1_line,
    update_from_readsb,
)


FENCE_LAT = 42.52862
FENCE_LON = -71.34803
FENCE_KM = 8.8


def sbs1(
    *,
    typ: int = 3,
    icao: str = "A1DE8D",
    callsign: str = "",
    alt: str = "",
    gs: str = "",
    track: str = "",
    lat: str = "",
    lon: str = "",
    vrate: str = "",
    squawk: str = "",
    ground: str = "",
) -> str:
    parts = [""] * 22
    parts[0] = "MSG"
    parts[1] = str(typ)
    parts[4] = icao
    parts[10] = callsign
    parts[11] = alt
    parts[12] = gs
    parts[13] = track
    parts[14] = lat
    parts[15] = lon
    parts[16] = vrate
    parts[17] = squawk
    parts[21] = ground
    return ",".join(parts)


def test_type3_with_blank_alt_is_none() -> None:
    update = parse_sbs1_line(
        sbs1(alt="", lat="42.4920", lon="-71.3083")
    )
    assert update is not None
    assert update.altitude_ft is None
    assert update.lat == 42.4920
    assert update.lon == -71.3083


def test_type3_blank_alt_is_not_zero() -> None:
    update = parse_sbs1_line(sbs1(alt="", lat="42.4920", lon="-71.3083"))
    assert update is not None
    assert update.altitude_ft != 0


def test_junk_line_returns_none() -> None:
    assert parse_sbs1_line("") is None
    assert parse_sbs1_line("hello") is None
    assert parse_sbs1_line("STA,1,2,3") is None
    assert parse_sbs1_line("MSG,9,,,A1DE8D") is None


def test_type3_without_lat_lon_returns_none() -> None:
    assert parse_sbs1_line(sbs1(alt="9525", lat="", lon="")) is None


def test_a1de8d_shaped_type3_parses() -> None:
    update = parse_sbs1_line(
        sbs1(icao="A1DE8D", alt="9525", lat="42.4920", lon="-71.3083")
    )
    assert update is not None
    assert update.msg_type == 3
    assert update.icao == "A1DE8D"
    assert update.altitude_ft == 9525
    assert update.lat == 42.4920
    assert update.lon == -71.3083


def test_haversine_a1de8d_about_5km() -> None:
    dist = haversine_km(42.4920, -71.3083, FENCE_LAT, FENCE_LON)
    assert 5.0 < dist < 5.5


def test_center_is_in_geofence() -> None:
    assert in_geofence(FENCE_LAT, FENCE_LON, FENCE_LAT, FENCE_LON, FENCE_KM)


def test_far_point_is_outside_geofence() -> None:
    assert not in_geofence(42.0, -71.0, FENCE_LAT, FENCE_LON, FENCE_KM)


def test_type1_then_type3_fills_callsign() -> None:
    state = AircraftState(icao="A1DE8D")
    apply_update(state, parse_sbs1_line(sbs1(typ=3, alt="4000", lat="42.52862", lon="-71.34803")), now=1.0)
    apply_update(state, parse_sbs1_line(sbs1(typ=1, callsign="N123AB")), now=2.0)
    assert state.callsign == "N123AB"
    assert state.lat == 42.52862
    assert state.altitude_ft == 4000


def test_type4_fills_track_without_wiping_lat() -> None:
    state = AircraftState(icao="A1DE8D")
    apply_update(
        state,
        parse_sbs1_line(sbs1(typ=3, alt="4000", lat="42.52862", lon="-71.34803")),
        now=1.0,
    )
    apply_update(
        state,
        parse_sbs1_line(sbs1(typ=4, gs="210", track="95", vrate="-512")),
        now=2.0,
    )
    assert state.lat == 42.52862
    assert state.lon == -71.34803
    assert state.gs_kt == 210
    assert state.track_deg == 95
    assert state.vrate_fpm == -512


def test_type2_sets_surface_position_and_on_ground() -> None:
    state = AircraftState(icao="A1DE8D")
    apply_update(
        state,
        parse_sbs1_line(sbs1(typ=2, lat="42.52862", lon="-71.34803")),
        now=1.0,
    )
    assert state.on_ground is True
    assert state.lat == 42.52862


def test_type6_sets_squawk() -> None:
    state = AircraftState(icao="A1DE8D")
    apply_update(state, parse_sbs1_line(sbs1(typ=6, squawk="1200")), now=1.0)
    assert state.squawk == "1200"


def test_type3_blank_alt_does_not_overwrite_existing_alt() -> None:
    state = AircraftState(icao="A1DE8D")
    apply_update(
        state,
        parse_sbs1_line(sbs1(typ=3, alt="4000", lat="42.52862", lon="-71.34803")),
        now=1.0,
    )
    apply_update(
        state,
        parse_sbs1_line(sbs1(typ=3, alt="", lat="42.52900", lon="-71.34803")),
        now=2.0,
    )
    assert state.altitude_ft == 4000
    assert state.lat == 42.52900


def test_is_approaching_when_distance_decreases() -> None:
    assert is_approaching(
        lat=42.50,
        lon=-71.34803,
        center_lat=FENCE_LAT,
        center_lon=FENCE_LON,
        prev_dist_km=5.0,
        track_deg=None,
    )


def test_is_approaching_when_track_points_at_center() -> None:
    brg = bearing_deg(42.40, FENCE_LON, FENCE_LAT, FENCE_LON)
    assert is_approaching(
        lat=42.40,
        lon=FENCE_LON,
        center_lat=FENCE_LAT,
        center_lon=FENCE_LON,
        prev_dist_km=None,
        track_deg=brg,
    )


def test_not_approaching_when_heading_away_and_distance_grows() -> None:
    assert not is_approaching(
        lat=42.40,
        lon=FENCE_LON,
        center_lat=FENCE_LAT,
        center_lon=FENCE_LON,
        prev_dist_km=1.0,
        track_deg=180.0,
    )


def test_update_from_readsb_fixture() -> None:
    state = AircraftState(icao="A1DE8D")
    update_from_readsb(
        state,
        {
            "hex": "a1de8d",
            "flight": "N123AB ",
            "lat": 42.52862,
            "lon": -71.34803,
            "alt_baro": 3500,
            "gs": 180,
            "track": 45,
            "baro_rate": -256,
            "squawk": "1200",
        },
        now=10.0,
    )
    assert state.icao == "A1DE8D"
    assert state.callsign == "N123AB"
    assert state.lat == 42.52862
    assert state.altitude_ft == 3500
    assert state.gs_kt == 180
    assert state.track_deg == 45
    assert state.vrate_fpm == -256
    assert state.squawk == "1200"
    assert state.last_seen == 10.0
