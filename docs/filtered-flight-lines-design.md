# Filtered flight lines

## Goal

A toolbar toggle draws every take that passes the current filter as one fitted flight line. Choosing a line selects that take, plays its archived WAV, and shows the flight characteristics for that pass.

The existing single-take chart stays in place while the toggle is off. Position dots, the fence, airways, snapshot squares, and join layers keep their current jobs in that mode.

## Decisions

- The toggle is a checkbox labeled **Filtered flights** in the chart toolbar. It starts off.
- "On the screen" means every take in the current filtered list (`visibleTakes()`), including takes outside the current map view. Turning the toggle on reframes the chart around those lines and the microphone fence.
- Each continuous ADS-B run becomes a least-squares segment from the first fix to the last fix. A run bends into two segments only when a point sits more than 0.35 km off that line and the run has at least four fixes. The corner between those two segments is replaced by a short quadratic fillet. Straight passes stay straight. Line caps are round.
- A time gap longer than 60 seconds, the existing track gap, starts a separate line for the same take.
- A run with fewer than two positions, or a fitted segment shorter than 50 m, draws nothing.
- Clicking a line uses the same selection path as clicking its row. The detail panel shows the player, the Download WAV link when a file exists, and the flight characteristics. Dragging the map does not select a line.
- Characteristics are heading, ground speed, altitude, closest distance, altitude at that closest point, and audio duration. Heading, speed, and altitude come from the track. Closest metrics and duration come from the take. Missing values are left out of the line of text.
- Overview geometry is computed on the server. The browser receives short polylines, not the raw SBS rows.

## Fit

Work in local meters around the run's first fix:

- easting: `(lon - lon0) * cos(lat0) * 111320`
- northing: `(lat - lat0) * 110540`

Fit the axis with the larger variance. Project the first and last fixes onto that axis. Those two projections are the segment.

Perpendicular residual is the split test. The split index is the farthest point that still leaves at least two fixes on each side. Each side is fitted again. The fillet replaces the shared corner: trim 15% of the shorter segment from the corner along each segment, then sample a quadratic Bezier at seven points, including both trim points. The drawn polyline is the outer start, those seven samples, and the outer end.

Heading is the initial bearing of the longest segment, rounded to an integer in `0..359`. Ground speed and altitude are the medians of finite `gs_kt` and `alt_ft` values on the take, rounded to integers. SBS altitude strings are parsed the same way as latitude.

## API

`GET /tracks?ids=1,2,3` returns:

```json
{
  "tracks": [
    {
      "take_id": 2,
      "lines": [[{"lat": 42.53, "lon": -71.35}, {"lat": 42.54, "lon": -71.36}]],
      "heading_deg": 214,
      "ground_speed_kt": 180,
      "altitude_ft": 4100
    }
  ]
}
```

- At most 100 ids. A missing, empty, non-integer, or oversized list is HTTP 400.
- Unknown take ids are omitted. One unknown id does not fail the request.
- Duplicate ids appear once, in first-seen order.
- `GET /takes/{id}/track` keeps its current `points`, `paths`, and `fence` fields, and adds a `flight` object with the same `lines`, `heading_deg`, `ground_speed_kt`, and `altitude_ft` keys.

The client asks for the visible take ids in chunks of 100. A generation counter drops responses that belong to an older filter.

## Chart interaction

While the toggle is on, the orange position dots for the selected take are not drawn. Fitted lines use `--track` (`#c2410c`) at 2 px. The selected line uses `#9a3412` at 3.5 px and is drawn last. Hit testing uses the existing 8 px segment distance. The topmost line wins. Hover text is ICAO, callsign, heading, and closest distance when those values exist on the loaded take row.

The microphone fence still comes from the selected take's track payload. Airways, snapshot, and join layers are unchanged.

Turning the toggle off clears the overview lines, restores the selected take's dots, and reframes that take.

## Detail panel

A `detail-flight` line sits between the existing meta line and the audio player:

`214° · 180 kt · 4100 ft · 1.2 km · 3900 ft at closest · 1:29`

Closest distance uses one decimal kilometer. Duration uses `audio_duration_s` as `m:ss`. The player source stays `/takes/{id}/play`. The download link stays `/takes/{id}/audio`.

Selecting from the take list shows the same characteristics, using `flight` on that take's track payload.

## Out of scope

- Changes to filter rules, verdicts, timezone formatting, or WAV encoding.
- Fitted lines for airways, snapshot markers, or join layers.
- A separate color for each aircraft, verdict, or altitude.
- Persisting the toggle, or drawing lines for takes beyond the 1,000 already loaded in the console.
