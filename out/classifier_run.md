# Classifier runs

Engine-family prototypes from scale-free motor features, with a telemetry baseline and a reject option. Identity fields are not inputs.

| run_utc | takes | date_range | fence | wavs_opened | clean | class_counts_by_hex | leave_one_hex_out audio | leave_one_hex_out telemetry | leave_one_day_out audio | leave_one_day_out telemetry | open_set | telemetry_support | clean_take_ids | result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-09-28T14:34:16.370671+00:00 | 925 | 2026-09-23 to 2026-09-27 | 4 km / 10000 ft | 254 | 78 | clean: jet 45 passes / 44 hexes / 5 dates; piston 11 passes / 11 hexes / 5 dates; turboprop 5 passes / 4 hexes / 3 dates. resolved: helicopter 5 passes / 3 hexes / 2 dates; jet 663 passes / 492 hexes / 5 dates; piston 57 passes / 43 hexes / 5 dates; turboprop 28 passes / 22 hexes / 5 dates | acc 0.583 reject 0.016 (n=61) | acc 0.712 reject 0.033 (n=61) | acc 0.440 reject 0.180 (n=61) | acc 0.676 reject 0.393 (n=61) | hold out jet: unknown 10/45 wrong 35; hold out piston: unknown 2/11 wrong 9; hold out turboprop: unknown 0/5 wrong 5 | met | 1,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,29,35,36,39,75,110,115,150,175,195,214,215,216,228,262,275,276,278,292,312,327,335,339,349,355,356,367,478,489,492,502,544,545,562,582,594,614,615,616,640,664,666,715,748,763,765,769,795,809,869,871,878,883,890,899,904,908,910,911,917,923 | scored |

## 2026-09-28T14:34:16.370671+00:00

Scored on fences with two supported families. Dirty takes stay out of the clean accuracy.

Telemetry support check: support rule met for 4 km / 10000 ft (helicopter, jet, piston, turboprop). 4 km / 10000 ft: helicopter 5 passes / 3 hexes / 2 dates; jet 663 passes / 492 hexes / 5 dates; piston 57 passes / 43 hexes / 5 dates; turboprop 28 passes / 22 hexes / 5 dates. This check is not an accuracy.

Compared with the previous row: No previous row.

Dirty takes: 847 (clip fraction above 0.05 137, clock not aligned 671, closest approach outside wav window 21, other closest approach in window 38, queue delay above 5s 56, queue delay missing 671, wav missing 671, wav window unknown 671). They are not in the clean accuracy.

Leave-one-hex-out audio by altitude band:

- 5000-8000ft: acc 0.500 reject 0.000 (n=8)
- <5000ft: acc 0.500 reject 0.030 (n=33)
- >=8000ft: acc 0.750 reject 0.000 (n=20)
