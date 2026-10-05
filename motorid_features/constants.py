"""Mic location and the pass-table column contract."""

MIC_LAT = 42.52862
MIC_LON = -71.34803
FT_TO_KM = 0.0003048

FRAME_S = 0.25
HOP_S = 0.10
LOUD_DB = 12.0
MOD_HZ_MIN = 15.0
MOD_HZ_MAX = 150.0
ENVELOPE_FS = 400
MIN_RANGE_CORR_FRAMES = 5
TRAIN_HANDFUL = 5

SNAPSHOT_KEYS = [
    "alert",
    "alt_baro",
    "alt_geom",
    "baro_rate",
    "category",
    "emergency",
    "flight",
    "geom_rate",
    "gs",
    "gva",
    "hex",
    "lat",
    "lon",
    "messages",
    "mlat",
    "nac_p",
    "nac_v",
    "nav_altitude_mcp",
    "nav_heading",
    "nav_modes",
    "nav_qnh",
    "nic",
    "nic_baro",
    "rc",
    "rssi",
    "sda",
    "seen",
    "seen_pos",
    "sil",
    "sil_type",
    "spi",
    "squawk",
    "tisb",
    "track",
    "type",
    "version",
]

SBS_NUMERIC_FIELDS = [
    "altitude",
    "ground_speed",
    "vertical_rate",
    "track",
    "lat",
    "lon",
]

SBS_AGG_STATS = ["count", "first", "last", "min", "max", "median", "at_cpa"]

AUDIO_COLUMNS = [
    "clip_fraction",
    "peak_rms_t_s",
    "peak_rms",
    "rms_p10",
    "rms_p50",
    "rms_p90",
    "loud_dur_s",
    "energy_before_peak",
    "energy_after_peak",
    "centroid_hz",
    "flatness",
    "rolloff_hz",
    "band_20_200",
    "band_200_1000",
    "band_1k_4k",
    "band_4k_8k",
    "mod_hz",
    "mod_prominence",
    "low_band_crest",
    "low_band_flatness",
    "harmonic_hz",
    "mod_hz_2",
    "mod_peak_ratio",
    "mod_share_15_40",
    "mod_share_40_80",
    "band_flux",
    "spectral_flux",
    "waveform_crest",
    "level_vs_range_corr",
]

BANDS = (
    ("band_20_200", 20.0, 200.0),
    ("band_200_1000", 200.0, 1000.0),
    ("band_1k_4k", 1000.0, 4000.0),
    ("band_4k_8k", 4000.0, 8000.0),
)

LABEL_COLUMNS = [
    "lookup_registration",
    "lookup_icao_type",
    "lookup_manufacturer",
    "lookup_model",
    "lookup_operator",
    "lookup_engine_code",
    "lookup_species",
    "engine_family",
    "label_resolved",
    "lookup_error",
]
