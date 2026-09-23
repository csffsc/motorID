"""Canned SBS-1 lines for catalog tests. No socket, no radio."""


def sbs(msg, icao, callsign="", alt="", gs="", track="", lat="", lon="", vr=""):
    parts = [""] * 22
    parts[0] = "MSG"
    parts[1] = str(msg)
    parts[4] = icao
    parts[10] = "" if callsign is None else str(callsign)
    parts[11] = "" if alt is None else str(alt)
    parts[12] = "" if gs is None else str(gs)
    parts[13] = "" if track is None else str(track)
    parts[14] = "" if lat is None else str(lat)
    parts[15] = "" if lon is None else str(lon)
    parts[16] = "" if vr is None else str(vr)
    return ",".join(parts)


# ~3.12 km from the fence center, under 10000 ft. Should open a take.
INSIDE_LAT = 42.5014
INSIDE_LON = -71.3571
INSIDE_ALT = 9625

# ~4.40 km, at the altitude cap. Outside a 4.0 km fence.
EDGE_LAT = 42.5094
EDGE_LON = -71.3950

# ~4.99 km east of the center.
FAR_LAT = 42.52862
FAR_LON = -71.28708124943162


def msg1(icao="AC90A8", callsign="UAL123"):
    return sbs(1, icao, callsign=callsign)


def msg4(icao="AC90A8", gs="250", track="180", vr="64"):
    return sbs(4, icao, gs=gs, track=track, vr=vr)


def msg3(icao="AC90A8", alt=INSIDE_ALT, lat=INSIDE_LAT, lon=INSIDE_LON, callsign=""):
    return sbs(3, icao, callsign=callsign, alt=alt, lat=lat, lon=lon)


def msg_unknown(icao="AC90A8"):
    return sbs(9, icao, callsign="NOISE")
