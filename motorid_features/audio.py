"""Level curve and motor measurements from one wav."""

import wave
from datetime import datetime

import numpy as np

from motorid_features.constants import (
    BANDS,
    ENVELOPE_FS,
    FRAME_S,
    HOP_S,
    LOUD_DB,
MIN_RANGE_CORR_FRAMES,
MOD_HZ_MAX,
MOD_HZ_MIN,
)

_LOW_BAND_HZ = (20.0, 500.0)
_HARMONIC_HZ = (40.0, 400.0)
# A harmonic series leaves one cepstral peak far above the other peaks in the
# quefrency band. Noise peaks sit together just above the cepstral median.
_HARMONIC_PEAK_RATIO = 8.0
_MOD_PEAK_GAP_HZ = 3.0
from motorid_features.telemetry import empty_audio

_FULL_SCALE = {
    1: 128.0,
    2: 32768.0,
    4: 2147483648.0,
}


def read_wav(path: str) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as handle:
        sample_rate = handle.getframerate()
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        frame_count = handle.getnframes()
        raw = handle.readframes(frame_count)
    scale = _FULL_SCALE.get(width)
    if scale is None:
        raise ValueError(f"unsupported sample width {width}")
    if width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0) / scale
    elif width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / scale
    else:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float64) / scale
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return np.ascontiguousarray(samples), sample_rate


def _band_power(power: np.ndarray, freqs: np.ndarray, low: float, high: float) -> float:
    mask = (freqs >= low) & (freqs < high)
    if not np.any(mask):
        return 0.0
    return float(np.sum(power[mask]))


def _frame_features(samples: np.ndarray, sample_rate: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    frame_n = int(round(FRAME_S * sample_rate))
    hop_n = int(round(HOP_S * sample_rate))
    if frame_n < 8 or hop_n < 1 or samples.size < frame_n:
        empty = np.zeros(0, dtype=np.float64)
        return empty, empty, np.zeros((0, len(BANDS))), np.zeros((0, 0))
    window = np.hanning(frame_n)
    starts = range(0, samples.size - frame_n + 1, hop_n)
    times: list[float] = []
    rms: list[float] = []
    bands: list[list[float]] = []
    spectra: list[np.ndarray] = []
    freqs = np.fft.rfftfreq(frame_n, d=1.0 / sample_rate)
    for start in starts:
        frame = samples[start : start + frame_n]
        times.append(start / sample_rate)
        rms.append(float(np.sqrt(np.mean(frame * frame))))
        spectrum = np.fft.rfft(frame * window)
        power = spectrum.real ** 2 + spectrum.imag ** 2
        spectra.append(power)
        bands.append([_band_power(power, freqs, low, high) for _, low, high in BANDS])
    return (
        np.asarray(times, dtype=np.float64),
        np.asarray(rms, dtype=np.float64),
        np.asarray(bands, dtype=np.float64),
        np.vstack(spectra) if spectra else np.zeros((0, freqs.size)),
    )


def _spectrum_stats(mean_power: np.ndarray, freqs: np.ndarray) -> tuple[float | None, float | None, float | None]:
    usable = (freqs >= 20.0) & np.isfinite(mean_power)
    if not np.any(usable):
        return None, None, None
    freq = freqs[usable]
    power = np.maximum(mean_power[usable], 0.0)
    total = float(np.sum(power))
    if total <= 0.0:
        return None, None, None
    centroid = float(np.sum(freq * power) / total)
    floor = np.maximum(power, 1e-20)
    flatness = float(np.exp(np.mean(np.log(floor))) / np.mean(floor))
    cumulative = np.cumsum(power) / total
    rolloff_index = int(np.searchsorted(cumulative, 0.85))
    rolloff_index = min(rolloff_index, freq.size - 1)
    return centroid, flatness, float(freq[rolloff_index])


def _low_band_tone(mean_power: np.ndarray, freqs: np.ndarray) -> tuple[float, float]:
    low, high = _LOW_BAND_HZ
    mask = (freqs >= low) & (freqs <= high)
    if not np.any(mask):
        return 0.0, 0.0
    power = np.maximum(mean_power[mask], 0.0)
    mean = float(np.mean(power))
    if mean <= 0.0:
        return 0.0, 0.0
    crest = float(np.max(power) / mean)
    floor = np.maximum(power, 1e-20)
    flatness = float(np.exp(np.mean(np.log(floor))) / mean)
    return crest, flatness


def _harmonic_hz(mean_power: np.ndarray, sample_rate: int) -> float:
    """Fundamental of the strongest real-cepstrum peak from 40 to 400 Hz.

    No peak above the cepstral median stores 0, so a jet with no tone stays scoreable.
    """
    magnitude = np.sqrt(np.maximum(mean_power, 0.0))
    if magnitude.size < 4 or float(np.max(magnitude)) <= 0.0:
        return 0.0
    cepstrum = np.fft.irfft(np.log(magnitude + 1e-20))
    low, high = _HARMONIC_HZ
    lag_min = int(np.ceil(sample_rate / high))
    lag_max = min(int(np.floor(sample_rate / low)), cepstrum.size - 2)
    if lag_min < 1 or lag_max <= lag_min + 1:
        return 0.0
    median = float(np.median(cepstrum[lag_min : lag_max + 1]))
    peaks: list[tuple[float, int]] = []
    for lag in range(lag_min + 1, lag_max):
        value = float(cepstrum[lag])
        if value > float(cepstrum[lag - 1]) and value >= float(cepstrum[lag + 1]) and value > median:
            peaks.append((value, lag))
    if not peaks:
        return 0.0
    peaks.sort(key=lambda item: item[0], reverse=True)
    strongest, lag = peaks[0]
    if len(peaks) > 1:
        others = np.asarray([value for value, _ in peaks[1:]], dtype=np.float64)
        typical = float(np.median(others))
        if typical > 0.0 and strongest < typical * _HARMONIC_PEAK_RATIO:
            return 0.0
    return float(sample_rate / lag)


def _second_peak(power: np.ndarray, freqs: np.ndarray, first_hz: float) -> tuple[float, float]:
    """Strongest interior local peak at least 3 Hz from the first. Absent peaks return 0."""
    best_power = None
    best_hz = 0.0
    if power.size < 3:
        return 0.0, 0.0
    for index in range(1, power.size - 1):
        hz = float(freqs[index])
        if abs(hz - first_hz) < _MOD_PEAK_GAP_HZ:
            continue
        value = float(power[index])
        if value <= float(power[index - 1]) or value < float(power[index + 1]):
            continue
        if best_power is None or value > best_power:
            best_power = value
            best_hz = hz
    return best_hz, 0.0 if best_power is None else best_power


def _envelope_features(
    samples: np.ndarray,
    sample_rate: int,
    start_s: float,
    end_s: float,
) -> dict[str, float | None]:
    missing = {
        "mod_hz": None,
        "mod_prominence": None,
        "mod_hz_2": 0.0,
        "mod_peak_ratio": 0.0,
        "mod_share_15_40": 0.0,
        "mod_share_40_80": 0.0,
    }
    i0 = max(0, int(start_s * sample_rate))
    i1 = min(samples.size, int(end_s * sample_rate))
    segment = samples[i0:i1]
    if segment.size < sample_rate:
        return missing
    decimation = max(1, sample_rate // ENVELOPE_FS)
    kernel = np.ones(decimation, dtype=np.float64) / decimation
    envelope = np.convolve(np.abs(segment), kernel, mode="valid")[::decimation]
    if envelope.size < 32:
        return missing
    envelope = envelope - float(np.mean(envelope))
    window = np.hanning(envelope.size)
    spectrum = np.fft.rfft(envelope * window)
    power = spectrum.real ** 2 + spectrum.imag ** 2
    freqs = np.fft.rfftfreq(envelope.size, d=decimation / sample_rate)
    band = (freqs >= MOD_HZ_MIN) & (freqs <= MOD_HZ_MAX)
    if not np.any(band):
        return missing
    band_power = power[band]
    band_freq = freqs[band]
    peak_index = int(np.argmax(band_power))
    peak_power = float(band_power[peak_index])
    peak_hz = float(band_freq[peak_index])
    median = float(np.median(band_power))
    prominence = None if median <= 0.0 else float(peak_power / median)
    second_hz, second_power = _second_peak(band_power, band_freq, peak_hz)
    total = float(np.sum(band_power))
    share_15_40 = 0.0
    share_40_80 = 0.0
    if total > 0.0:
        share_15_40 = float(np.sum(band_power[(band_freq >= 15.0) & (band_freq < 40.0)]) / total)
        share_40_80 = float(np.sum(band_power[(band_freq >= 40.0) & (band_freq < 80.0)]) / total)
    return {
        "mod_hz": peak_hz,
        "mod_prominence": prominence,
        "mod_hz_2": 0.0 if second_power <= 0.0 else second_hz,
        "mod_peak_ratio": 0.0 if peak_power <= 0.0 or second_power <= 0.0 else float(second_power / peak_power),
        "mod_share_15_40": share_15_40,
        "mod_share_40_80": share_40_80,
    }


def _band_flux(loud_bands: np.ndarray) -> float:
    if loud_bands.shape[0] < 2:
        return 0.0
    totals = loud_bands.sum(axis=1, keepdims=True)
    shares = np.zeros_like(loud_bands)
    positive = totals[:, 0] > 0.0
    shares[positive] = loud_bands[positive] / totals[positive]
    deltas = np.abs(np.diff(shares, axis=0)).sum(axis=1)
    return float(np.mean(deltas))


def _spectral_flux(loud_spectra: np.ndarray) -> float:
    if loud_spectra.shape[0] < 2:
        return 0.0
    magnitudes = np.sqrt(np.maximum(loud_spectra, 0.0))
    previous = magnitudes[:-1]
    following = magnitudes[1:]
    numerator = np.sum(previous * following, axis=1)
    denominator = np.linalg.norm(previous, axis=1) * np.linalg.norm(following, axis=1)
    similarity = np.divide(numerator, denominator, out=np.zeros_like(numerator), where=denominator > 0.0)
    return float(np.mean(1.0 - similarity))


def _waveform_crest(samples: np.ndarray, sample_rate: int, start_s: float, end_s: float) -> float:
    i0 = max(0, int(start_s * sample_rate))
    i1 = min(samples.size, int(np.ceil(end_s * sample_rate)))
    span = samples[i0:i1]
    if span.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(span * span)))
    if rms <= 0.0:
        return 0.0
    return float(np.max(np.abs(span)) / rms)


def _range_correlation(
    times_s: np.ndarray,
    rms: np.ndarray,
    wav_t0: datetime | None,
    slant_series: list[tuple[datetime, float]],
) -> float | None:
    if wav_t0 is None or len(slant_series) < 2 or times_s.size == 0:
        return None
    slant_t = np.asarray([item[0].timestamp() for item in slant_series], dtype=np.float64)
    slant_v = np.asarray([item[1] for item in slant_series], dtype=np.float64)
    order = np.argsort(slant_t)
    slant_t = slant_t[order]
    slant_v = slant_v[order]
    # interp needs strictly increasing x
    unique_t, unique_index = np.unique(slant_t, return_index=True)
    unique_v = slant_v[unique_index]
    if unique_t.size < 2:
        return None
    frame_t = wav_t0.timestamp() + times_s
    inside = (frame_t >= unique_t[0]) & (frame_t <= unique_t[-1])
    if int(np.count_nonzero(inside)) < MIN_RANGE_CORR_FRAMES:
        return None
    slant = np.interp(frame_t[inside], unique_t, unique_v)
    level = rms[inside]
    if float(np.std(slant)) == 0.0 or float(np.std(level)) == 0.0:
        return None
    return float(np.corrcoef(level, slant)[0, 1])


def measure(
    samples: np.ndarray,
    sample_rate: int,
    take_id: int,
    wav_t0: datetime | None,
    slant_series: list[tuple[datetime, float]],
) -> tuple[list[dict], dict]:
    features = empty_audio()
    if samples.size == 0:
        return [], features
    clipped = np.count_nonzero(np.abs(samples) >= 0.99)
    features["clip_fraction"] = float(clipped) / float(samples.size)
    times, rms, bands, spectra = _frame_features(samples, sample_rate)
    frames: list[dict] = []
    for index, t_s in enumerate(times):
        frames.append(
            {
                "take_id": take_id,
                "t_s": float(t_s),
                "rms": float(rms[index]),
                "band_20_200": float(bands[index, 0]),
                "band_200_1000": float(bands[index, 1]),
                "band_1k_4k": float(bands[index, 2]),
                "band_4k_8k": float(bands[index, 3]),
            }
        )
    if times.size == 0:
        return frames, features
    peak_index = int(np.argmax(rms))
    peak_rms = float(rms[peak_index])
    features["peak_rms_t_s"] = float(times[peak_index])
    features["peak_rms"] = peak_rms
    features["rms_p10"] = float(np.percentile(rms, 10))
    features["rms_p50"] = float(np.percentile(rms, 50))
    features["rms_p90"] = float(np.percentile(rms, 90))
    if peak_rms > 0.0:
        threshold = peak_rms * (10.0 ** (-LOUD_DB / 20.0))
        loud = rms >= threshold
    else:
        loud = np.zeros(rms.shape, dtype=bool)
    features["loud_dur_s"] = float(np.count_nonzero(loud)) * HOP_S
    before = times < times[peak_index]
    after = times > times[peak_index]
    features["energy_before_peak"] = float(np.sum(rms[before] ** 2))
    features["energy_after_peak"] = float(np.sum(rms[after] ** 2))
    if np.any(loud):
        mean_power = np.mean(spectra[loud], axis=0)
        loud_bands = np.sum(bands[loud], axis=0)
        total_power = float(np.sum(mean_power))
        frame_n = int(round(FRAME_S * sample_rate))
        freqs = np.fft.rfftfreq(frame_n, d=1.0 / sample_rate)
        centroid, flatness, rolloff = _spectrum_stats(mean_power, freqs)
        features["centroid_hz"] = centroid
        features["flatness"] = flatness
        features["rolloff_hz"] = rolloff
        if total_power > 0.0:
            # Shares use the same band sums as the frame curve, over the loud stretch.
            band_total = float(np.sum(loud_bands))
            if band_total > 0.0:
                for index, (name, _, _) in enumerate(BANDS):
                    features[name] = float(loud_bands[index] / band_total)
        loud_times = times[loud]
        loud_start = float(loud_times[0])
        loud_end = float(loud_times[-1] + FRAME_S)
        features["low_band_crest"], features["low_band_flatness"] = _low_band_tone(mean_power, freqs)
        features["harmonic_hz"] = _harmonic_hz(mean_power, sample_rate)
        features.update(_envelope_features(samples, sample_rate, loud_start, loud_end))
        features["band_flux"] = _band_flux(bands[loud])
        features["spectral_flux"] = _spectral_flux(spectra[loud])
        features["waveform_crest"] = _waveform_crest(samples, sample_rate, loud_start, loud_end)
    features["level_vs_range_corr"] = _range_correlation(times, rms, wav_t0, slant_series)
    return frames, features
