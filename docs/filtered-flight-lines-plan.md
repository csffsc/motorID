# Filtered flight lines implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a Filtered flights toggle that draws one fitted line per visible take and selects that take's WAV and flight characteristics when the line is chosen.

**Architecture:** A pure fitter in `console_tracks.py` turns position fixes into short polylines and summary numbers. `GET /tracks?ids=` returns those polylines for the filtered list. The console draws and hit-tests them, and the existing take-selection path fills the player and a new characteristics line.

**Tech Stack:** Python 3.12 stdlib, SQLite catalog, `unittest`, one console page in `console/index.html`.

## Global Constraints

- Branch `csffsc/filtered-flight-lines-ee47`, stacked on `csffsc/restore-take-filters-ee47`. Pull requests for this work target that branch until it merges, then `main`.
- Imports stay at the top of each module.
- No new runtime dependency, environment variable, or catalog migration.
- UTC storage and `MOTORID_TIME_ZONE` display stay as they are.
- `/play` remains the player URL. `/audio` remains the original-file download.
- Raw SBS rows are read-only.
- Toggle default is off.
- Fit constants: 0.35 km split residual, 4 fixes minimum to split, 15% fillet of the shorter segment, 7 Bezier samples, 50 m minimum segment, 60 s path gap, 100 ids per request, 8 px hit distance.
- Heading, ground speed, and altitude are integer displays. Closest distance is one decimal kilometer.

---

### Task 1: Fit a flight line

**Files:**

- Create: `tests/test_flight_lines.py`
- Modify: `console_tracks.py`

**Interfaces:**

- Consumes: position dicts from `position_points` (`lat`, `lon`, `alt_ft`, `gs_kt`, `recv_at`).
- Produces: `flight_line(points) -> dict | None` with `lines`, `heading_deg`, `ground_speed_kt`, `altitude_ft`.

- [ ] **Step 1: Write the failing tests**

Cover these cases in `tests/test_flight_lines.py`:

- Two fixes 1 km apart on a north-south line return one two-point line, heading `0` or `180` matching first-to-last order, and endpoints within 30 m of the input fixes.
- Five collinear fixes return one segment. The maximum perpendicular residual of the inputs to that segment is under 1 m.
- Six fixes with a 1 km corner, four or more on the run, return two straight portions joined by a fillet. The middle sample of the fillet is farther from the sharp corner than 0, and closer to the corner than either outer endpoint.
- A 90-second gap, using the same point shape as `path_groups`, returns two separate lines.
- One fix, and a pair 10 m apart, return `lines == []` while numeric summaries still populate when speed or altitude exists.
- Altitude strings `"1200"` and ground speeds `90`, `110`, `100` median to `100` kt and `1200` ft.
- A non-numeric altitude is ignored by the median.

- [ ] **Step 2: Run the tests and confirm they fail**

```bash
python3 -m unittest tests.test_flight_lines -v
```

- [ ] **Step 3: Implement `flight_line`**

Put the fitter in `console_tracks.py`. Reuse `path_groups` and `GAP_SECONDS`. Project around the first fix with the meter scales in the design. Fit the higher-variance axis. Split only on the 0.35 km rule. Build the fillet with a quadratic Bezier. Round heading with `int(round(bearing)) % 360`. Median uses the middle value of an odd count and the mean of the two middle values of an even count, then rounds.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
python3 -m unittest tests.test_flight_lines -v
```

- [ ] **Step 5: Commit**

```bash
git add tests/test_flight_lines.py console_tracks.py
git commit -m "feat: fit an aesthetic line through a take"
```

### Task 2: Serve overview lines and attach them to one track

**Files:**

- Modify: `console_tracks.py` (`track_payload`)
- Modify: `review_api.py` (`do_GET`, new `_tracks`)
- Modify: `tests/test_console.py`
- Modify: `tests/test_review_api.py`

**Interfaces:**

- Consumes: `flight_line` and `track_payload`.
- Produces: `GET /tracks?ids=` and a `flight` object on `GET /takes/{id}/track`.

- [ ] **Step 1: Write the failing API tests**

In `tests/test_review_api.py`, add coverage that:

- Two known takes return two `tracks` entries whose `lines` match `flight_line` on their stored positions.
- An unknown id mixed into a valid list is omitted and the status stays 200.
- Duplicate ids return one entry.
- Missing `ids`, `ids=`, `ids=0`, `ids=abc`, and 101 ids return 400.
- The existing single-take track test still sees `points` and `paths`, and now also sees `flight.lines`.

Use the position-take helper pattern already in `tests/test_console.py` if the review API fixture needs SBS rows. Keep the path-jail audio tests unchanged.

- [ ] **Step 2: Run the new tests and confirm they fail**

```bash
python3 -m unittest tests.test_review_api tests.test_console.ConsoleTests.test_track_orders_points_and_splits_a_90_second_gap -v
```

- [ ] **Step 3: Implement the route**

Add `flight` inside `track_payload` from `flight_line(points)`. Add `overview_tracks(catalog, ids)` that calls the same helper per existing take. Route `parts == ["tracks"]` in `do_GET` before the generic 404. Parse `ids` by splitting on commas. Reject the request when the list is empty, contains a non-positive integer, or is longer than 100.

- [ ] **Step 4: Run the tests and confirm they pass**

```bash
python3 -m unittest tests.test_review_api tests.test_console.ConsoleTests.test_track_orders_points_and_splits_a_90_second_gap tests.test_flight_lines -v
```

- [ ] **Step 5: Commit**

```bash
git add console_tracks.py review_api.py tests/test_review_api.py tests/test_console.py
git commit -m "feat: serve fitted lines for a set of takes"
```

### Task 3: Toggle, draw, and select

**Files:**

- Modify: `console/index.html`
- Modify: `tests/test_console.py`

**Interfaces:**

- Consumes: `GET /tracks?ids=` and `visibleTakes()`.
- Produces: checkbox `#show-filtered-lines`, overview drawing, line hit targets tagged with `take_id`, and `#detail-flight`.

- [ ] **Step 1: Write the failing console contract test**

Assert the page contains:

- `<input type="checkbox" id="show-filtered-lines">` and the label text `Filtered flights`.
- `state.showFilteredLines = false`.
- A loader that requests `/tracks?ids=` from the visible take ids in chunks of 100, and ignores a response when the generation changed.
- Drawing that skips `drawTrack` while the toggle is on, strokes each overview line, and pushes hits whose `kind` is `flight` and whose `take_id` is the row id.
- A pointer-up path that calls `selectTake` only when the pointer moved less than 5 px and the hit is a flight line.
- `#detail-flight` updated from `track.flight` plus `detail.closest_distance_km`, `detail.closest_altitude_ft`, and `detail.audio_duration_s`.
- The player assignment remains `"/takes/" + detail.id + "/play"`.

- [ ] **Step 2: Run the contract test and confirm it fails**

```bash
python3 -m unittest tests.test_console.ConsoleTests.test_filtered_flight_lines_toggle -v
```

- [ ] **Step 3: Implement the console behavior**

Add the checkbox to `#toolbar`. On change, set the flag, increment the generation, and either load overview tracks or clear them. An empty visible list clears the lines and does not call `/tracks`. Reload overview tracks at the end of `onFilterInput` while the toggle is on. Extend `trackBox` with overview coordinates so the chart frames every filtered line. Draw selected lines last. On hover, flight hits show ICAO, callsign, heading, and closest distance from the matching take row. On a small pointer-up, call the existing `selectTake`. Render `#detail-flight` from the selected track's `flight` object and the detail fields. Leave `renderDetail` playback and download behavior in place.

- [ ] **Step 4: Run the console suite and confirm it passes**

```bash
python3 -m unittest tests.test_console -v
```

- [ ] **Step 5: Commit**

```bash
git add console/index.html tests/test_console.py
git commit -m "feat: toggle fitted lines for filtered takes"
```

### Task 4: Operator note and full verification

**Files:**

- Modify: `installation_instructions.md`

- [ ] **Step 1: Document the control**

Add a short paragraph to the console section: the Filtered flights checkbox draws the current filtered list as fitted lines; choosing a line opens that take's audio and characteristics; the checkbox starts off; no new setting or migration is required.

- [ ] **Step 2: Run the full suites**

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest test_audiorecord test_geofence test_pass_tracker -q
```

- [ ] **Step 3: Headed Chrome smoke**

Seed three takes: a straight WAV pass, a bent WAV pass, and a pass with no WAV. Apply a filter that hides one of them. Turn on Filtered flights. Confirm only the visible takes have lines, the dots are gone, a click loads `/play` for the WAV take, the characteristics text includes heading and closest distance, and the hidden take has no line. Turn the toggle off and confirm the selected take's dots return.

- [ ] **Step 4: Commit and update the pull request**

```bash
git add installation_instructions.md
git commit -m "docs: explain filtered flight lines"
```

Push `csffsc/filtered-flight-lines-ee47` and update its pull request against `csffsc/restore-take-filters-ee47`.

## Self-review

- The fitter, the batch route, and the toggle are one sequence. The route has no purpose without the fitter, and the toggle has no payload without the route.
- No placeholder thresholds remain. The numbers in the design match the global constraints.
- Single-take dots remain available because the toggle defaults off and Task 3 skips `drawTrack` only while it is on.
- Selection reuses `selectTake`, so the WAV player and download link stay on their current URLs.
