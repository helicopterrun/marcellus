"""Pydantic response models for the app-facing `/v1` JSON surface.

These describe the wire shape the iOS app (Elsinore/FrigateKit) already
decodes today -- they must never change what a route emits. `extra="forbid"`
so an undeclared key fails validation loudly in tests instead of being
silently stripped in prod.

Two usage patterns, chosen per route (see the routes themselves for which):

1. Plain `response_model=` on the decorator, for routes whose dict is
   unconditionally complete (every declared key present on every response,
   only its *value* ever null). FastAPI validates + re-serialises through
   the model.
2. Validate-then-return: the route keeps building its own dict (so ETag
   bytes / conditionally-omitted keys are untouched) and calls
   `Model.model_validate(body)` purely as a contract check before handing
   the same dict to its own serialiser. Used for `_etagged` responses and
   for any route that omits a key entirely rather than emitting it as
   `null` (e.g. `motion_unavailable`, `highlights[].events`,
   `objects[].members`) -- those use `response_model_exclude_unset=True`
   instead so a key genuinely absent from the route's dict stays absent
   rather than round-tripping through the model as an explicit `null`.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------
# /v1/capabilities
# --------------------------------------------------------------------------


class ScrubCacheCapabilities(_Wire):
    enabled: bool
    format: str
    cameras: list[str]
    generated: bool
    intervals: list[float]
    #: `GET /v1/scrub/{camera}/sheet/{spec}/cell/{index}` is served. Additive.
    cells: bool = False


class ProxyCapabilities(_Wire):
    enabled: bool


class PushCapabilities(_Wire):
    enabled: bool
    transport: str
    attention_subjects: list[str]
    #: Attention ladder version (v3: settings carry `ladder`). Additive.
    ladder_version: int
    #: `PUT /v1/push/devices/...` accepts a per-install `relay_credential`.
    #: Additive; absent on older sidecars.
    relay_credentials: bool = False
    #: One Notification Center row per visit (`push.encounter_merge`).
    visit_rows: bool = False


class DecisionsCapabilities(_Wire):
    enabled: bool


class MotionCapabilities(_Wire):
    #: `/v1/motion` may carry `rate`/`recorded`/`rate_reference`/`rate_unit`.
    #: Additive; the whole `motion` block is absent on older sidecars.
    rate: bool
    #: `/v1/motion/{camera}/noise` is served. Additive.
    noise: bool = False
    #: `/v1/motion/{camera}/heatmap` is served (Frigate 0.18+). Additive.
    heatmap: bool = False


class HighlightsCapabilities(_Wire):
    #: `/v1/highlights` items carry `id`, and `severity` when known.
    #: Additive; the whole `highlights` block is absent on older sidecars.
    id: bool
    severity: bool


class SearchCapabilities(_Wire):
    enabled: bool
    related_events: bool


class UnifiProtectCapabilities(_Wire):
    enabled: bool
    cameras: list[str]
    lcd_message: bool
    ring_snapshot: bool


class EncountersCapabilities(_Wire):
    enabled: bool
    loops: bool
    tags: bool
    filters: list[str]


class PeopleCapabilities(_Wire):
    #: Mirrors `face_enrich.enabled`; `filters`/`sorts` are empty while disabled.
    enabled: bool
    filters: list[str]
    sorts: list[str]
    #: `GET /v1/people/merge-suggestions` and its `.../dismiss` exist (additive;
    #: absent on older sidecars, false while `enabled` is false).
    merge_suggestions: bool
    #: `GET /v1/encounters` accepts `person=<id>` (additive; same gate).
    encounter_filter: bool
    #: `GET /v1/people/by-events` exists (additive; same gate).
    event_lookup: bool


class ExternalSourceCapability(_Wire):
    id: str
    kind: str
    name: str
    enabled: bool
    # A hint only (cached service state); `/healthz` is authoritative.
    healthy: bool
    subjects: list[str]
    # Any of "poster", "stills", "clip", "audio".
    media: list[str]
    #: The device's continuous microphone history is configured on
    #: (`mic_history`). Says nothing about whether the caller may use it
    #: (LAN only). Additive.
    audio_history: bool = False


class ExternalSourcesCapabilities(_Wire):
    enabled: bool
    sources: list[ExternalSourceCapability]


class ChangeCapabilities(_Wire):
    #: `/v1/scrub/{camera}/change` (+ blobs) is served. motion spec §4.2.
    enabled: bool
    grid_w: int
    levels: int
    #: `/v1/scrub/{camera}/activity` (per-frame record heads) is served.
    activity: bool = False
    #: `/sheets` entries carry `change_count` / `change_url`.
    sheet_fields: bool = False


class CondensedCapabilities(_Wire):
    #: `/v1/condensed/{camera}` is served; `max_span_s` bounds one request.
    enabled: bool
    max_span_s: float


class InboxCapabilities(_Wire):
    #: `/v1/inbox`, `/v1/inbox/verdict`, `/v1/inbox/undo` are served.
    enabled: bool
    #: Items offered per local day (`triage.daily_budget`).
    daily_budget: int
    #: Frigate+ is configured in Frigate, so a verdict can queue an upload.
    plus: bool
    #: Seconds a queued upload waits before it is sent (the undo window).
    undo_window_s: float


class LabelsCapabilities(_Wire):
    #: `PUT/DELETE /v1/events/{id}/label` and `GET /v1/labels` are served.
    enabled: bool


class MissedCapabilities(_Wire):
    #: The wildlife finder is on (`wildlife.enabled`); `/v1/missed*` is served
    #: either way and is simply empty when it never ran.
    enabled: bool
    #: Cameras the finder scans.
    cameras: list[str]
    #: Visits and their images are deleted after this many days.
    retention_days: int


class SiteCapabilities(_Wire):
    """`site` block of `/v1/capabilities` (docs/site-api.md)."""

    model: bool
    objects_live: bool
    model_version: str | None


class CapabilitiesResponse(_Wire):
    version: str
    scrub_cache: ScrubCacheCapabilities
    #: Additive (motion visibility); absent on older sidecars.
    change: ChangeCapabilities | None = None
    condensed: CondensedCapabilities | None = None
    proxy: ProxyCapabilities
    push: PushCapabilities
    decisions: DecisionsCapabilities
    motion: MotionCapabilities
    highlights: HighlightsCapabilities
    search: SearchCapabilities
    unifi_protect: UnifiProtectCapabilities
    encounters: EncountersCapabilities
    people: PeopleCapabilities
    external_sources: ExternalSourcesCapabilities
    #: Review inbox, event labels and missed detections. Additive; absent
    #: on older sidecars.
    inbox: InboxCapabilities | None = None
    labels: LabelsCapabilities | None = None
    missed: MissedCapabilities | None = None
    #: Site model + live objects in site feet; absent on older sidecars.
    site: SiteCapabilities | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_site(self, handler: Any) -> Any:
        """Drop `site` when it is None and change nothing else: the block is
        absent (not null) unless the site model or pack is configured."""
        data = handler(self)
        if isinstance(data, dict) and data.get("site") is None:
            data.pop("site", None)
        return data


# --------------------------------------------------------------------------
# /v1/coverage/{camera}  (§4.4) -- validate-then-return, `_etagged`
# --------------------------------------------------------------------------


class CoverageResponse(_Wire):
    camera: str
    queried: list[float]
    recorded: list[tuple[float, float]]
    latest_segment_end: float | None
    authoritative_through: float
    scrub_retention_days: int
    recording_retention_days: float | None


# --------------------------------------------------------------------------
# /v1/scrub/{camera}/sheets  (§4.3) -- validate-then-return, `_etagged`
# --------------------------------------------------------------------------


class SheetItem(_Wire):
    url: str
    start: float
    interval: float
    cols: int
    rows: int
    cell_w: int
    cell_h: int
    count: int
    #: With change grids enabled, on decode-tier sheets: how many of this
    #: sheet's frames have a grid (can trail `count` for up to a minute), and
    #: the blob for them when there is at least one. Absent on derived tiers
    #: and on sidecars without change grids.
    change_count: int | None = None
    change_url: str | None = None


class SheetsResponse(_Wire):
    sheets: list[SheetItem]


# --------------------------------------------------------------------------
# /v1/scrub/{camera}/change  (motion spec §4.2) -- validate-then-return
# --------------------------------------------------------------------------


class ChangeGridItem(_Wire):
    #: Blob covering the sheet's first `count` frames (`count` can trail the
    #: sheet's own while grids catch up; the uncovered tail is in `missing`).
    url: str
    start: float
    interval: float
    count: int
    grid_w: int
    grid_h: int
    levels: int
    #: "consecutive": each frame diffed against the one before it.
    basis: str


class ChangeSpan(_Wire):
    start: float
    end: float


class ChangeGridsResponse(_Wire):
    camera: str
    grids: list[ChangeGridItem]
    #: Spans of published sheets that have no grid yet.
    missing: list[ChangeSpan]


# --------------------------------------------------------------------------
# /v1/scrub/{camera}/activity  (motion spec §4.2a) -- validate-then-return
# --------------------------------------------------------------------------


class ActivityRun(_Wire):
    #: Frames contiguous on the tier grid: frame k is at start + k*interval.
    start: float
    count: int
    #: base64 of `count` 4-byte record heads, exactly as in the blob:
    #: status u8 (bits 0-1 status, bit 7 night), score u8, hot u16 LE.
    heads: str


class ActivityResponse(_Wire):
    camera: str
    interval: float
    grid_w: int
    grid_h: int
    format: str
    runs: list[ActivityRun]
    #: Spans of published sheets in the window with no grid yet.
    missing: list[ChangeSpan]


# --------------------------------------------------------------------------
# /v1/condensed/{camera}  (motion spec §4.3) -- validate-then-return
# --------------------------------------------------------------------------


class CondensedRun(_Wire):
    #: "change" | "static" | "unknown"; runs tile [start, end) exactly.
    kind: str
    start: float
    end: float
    #: change runs: highest counted level (1..3) and frame count.
    peak: int | None = None
    frames: int | None = None
    #: static runs: the one frame to show (its first; may precede `start` by
    #: less than `interval` when the run is clipped to the window).
    frame: float | None = None


class CondensedResponse(_Wire):
    camera: str
    interval: float
    level: int
    grid_w: int
    grid_h: int
    runs: list[CondensedRun]
    kept_frames: int
    total_frames: int
    #: Noisy cells left out of the count, per regime ("day"/"night").
    noisy_cells_ignored: dict[str, int]
    #: Per regime: noisy cells cover more than change.noise_max_cover of the
    #: frame -- a threshold/tuning problem, reported rather than hidden.
    noise_dominated: dict[str, bool]


# --------------------------------------------------------------------------
# /v1/motion/{camera}/heatmap  (motion spec §4.4) -- validate-then-return
# --------------------------------------------------------------------------


class HeatmapBucket(_Wire):
    start: float
    #: Recording segments whose midpoint falls in the bucket.
    segments: int
    #: Fraction (0..1) of the bucket's seconds covered by recordings.
    recorded: float
    #: Sparse "row*16+col" -> summed motion-box count. Empty = no motion
    #: (or, before `heatmap_since`, no heatmap recorded at all).
    cells: dict[str, int]


class HeatmapResponse(_Wire):
    camera: str
    start: float
    end: float
    scale: float
    grid_w: int
    grid_h: int
    #: Always "frigate": coarse, post-mask, one value per ~10 s segment.
    source: str
    #: Oldest segment carrying a heatmap (Frigate 0.18 upgrade); before it,
    #: empty cells mean "unknown", not "no motion". null = none yet.
    heatmap_since: float | None
    buckets: list[HeatmapBucket]


# --------------------------------------------------------------------------
# /v1/motion/{camera}/noise  (motion spec §4.5) -- validate-then-return
# --------------------------------------------------------------------------


class NoiseRegime(_Wire):
    frames: int
    #: Row-major per-cell share (0..1) of the regime's frames at >= level.
    cells: list[float]
    noisy_cells: int
    noise_dominated: bool
    #: Too few frames in the window to trust; nothing is suppressed.
    baseline: bool


class SuggestTrial(_Wire):
    level: int
    min_cells: int
    #: Share of the replay window's frames /v1/condensed would show.
    kept_share: float
    #: Share of object arrivals with a change frame; null with none to judge.
    event_recall: float | None


class SuggestedSettings(_Wire):
    """What to pass to /v1/condensed for this camera (spec §5.4)."""

    level: int
    min_cells: int
    kept_share: float
    event_recall: float | None
    #: target_met | fewest_kept
    reason: str
    #: Object arrivals the recall was judged on.
    events: int
    interval: float
    window_h: float
    computed_at: float


class SuggestionStatus(_Wire):
    #: ready | needs_history | too_few_events | no_grids | error | not_computed
    status: str
    computed_at: float | None = None
    #: Days of rollup so far (ready needs `window_d`).
    history_d: float | None = None
    events: int | None = None
    trials: list[SuggestTrial] = Field(default_factory=list)


class NoiseResponse(_Wire):
    camera: str
    interval: float
    level: int
    grid_w: int
    grid_h: int
    window_d: int
    max_share: float
    regimes: dict[str, NoiseRegime]
    #: Null until the camera has `window_d` days of history and enough events.
    suggested: SuggestedSettings | None = None
    suggestion: SuggestionStatus | None = None


# --------------------------------------------------------------------------
# /v1/reel/{camera}  (§4.5) -- validate-then-return, `_etagged`
# --------------------------------------------------------------------------


class ReelFrame(_Wire):
    start: float
    interval: float
    count: int


class ReelMotion(_Wire):
    start: float
    interval: float
    values: list[float]


# --------------------------------------------------------------------------
# /v1/motion/{camera}  (§4.6) -- validate-then-return (optional keys are
# omitted, never null)
# --------------------------------------------------------------------------


class MotionResponse(ReelMotion):
    #: Frigate could not answer; `values` is a zero fill, not "no motion".
    motion_unavailable: bool | None = None
    #: Additive, present only when the sidecar could read `frigate.db` in
    #: time; same grid as `values`. Frigate's per-segment motion counter per
    #: recorded second (comparable within one camera only).
    rate: list[float] | None = None
    #: Fraction (0..1) of each bucket covered by recordings (with `rate`).
    recorded: list[float] | None = None
    #: The camera's 95th-percentile 5-minute `rate` over the last 7 days;
    #: absent until computed, or with under an hour of recordings.
    rate_reference: float | None = None
    #: `"motion_per_recorded_second"` whenever `rate` is present.
    rate_unit: str | None = None


class ReelPathSummary(_Wire):
    drift: list[list[float]]
    dwell: list[list[float]]


class ReelContinuation(_Wire):
    camera: str
    event_id: str
    start: float


class ReelEvent(_Wire):
    id: str
    label: str
    zones: list[str]
    start: float
    end: float | None
    score: float | None
    sub_label: str | None
    has_clip: bool
    has_snapshot: bool
    path: ReelPathSummary | None
    continues: ReelContinuation | None
    #: Animal events only, once classified (minutes after the event ends).
    species: EventSpecies | None = None
    #: Frigate's `data.box` as stored: [x, y, w, h], 0..1 of the camera
    #: picture. Null when Frigate recorded none.
    box: list[float] | None = None


class ReelReview(_Wire):
    id: str
    start: float
    end: float | None
    severity: str
    objects: list[Any]
    zones: list[Any]
    detections: list[Any]


class ReelResponse(_Wire):
    queried: list[float]
    recorded: list[tuple[float, float]]
    latest_segment_end: float | None
    authoritative_through: float
    frames: list[ReelFrame]
    motion: ReelMotion
    events: list[ReelEvent]
    reviews: list[ReelReview]
    motion_unavailable: bool | None = None


# --------------------------------------------------------------------------
# /v1/highlights/{camera}  (§4.7) -- response_model, exclude_unset
# (`events` is only emitted at all when `cluster_s` groups a run of events)
# --------------------------------------------------------------------------


class HighlightItem(_Wire):
    #: Frigate event id; for a `cluster_s` destination, the earliest member's.
    #: Additive; omitted by older sidecars.
    id: str | None = None
    #: Strongest `max_severity` among the members; omitted when unknown.
    severity: Literal["alert", "detection"] | None = None
    start: float
    end: float | None
    reason: str
    score: float | None
    events: int | None = None


class HighlightsResponse(_Wire):
    highlights: list[HighlightItem]


# --------------------------------------------------------------------------
# /v1/events/search -- plain response_model (every key always present)
# --------------------------------------------------------------------------


class SearchResultItem(_Wire):
    id: str
    camera: str
    label: str
    sub_label: str | None
    zones: list[Any]
    start_time: float
    end_time: float | None
    has_clip: bool
    has_snapshot: bool
    data: dict[str, Any]
    search_distance: float | None
    search_source: str
    #: Animal events only, once classified.
    species: EventSpecies | None = None


# --------------------------------------------------------------------------
# /v1/events/{event_id}/related -- plain response_model
# --------------------------------------------------------------------------


class RelatedItem(_Wire):
    camera: str
    event_id: str
    start_time: float
    end_time: float | None
    label: str
    score: Any = None
    source: str


class RelatedResponse(_Wire):
    event_id: str
    related: list[RelatedItem]


# --------------------------------------------------------------------------
# /v1/push/map/live -- response_model, exclude_unset
# (`stale` and `objects[].members` are only emitted when applicable)
# --------------------------------------------------------------------------


class MapLiveMember(_Wire):
    camera: str
    track_id: str
    x: float
    y: float
    forward_ft: float
    age_s: float
    #: Additive: "site_pack" | "flat", and the site pack's height (ft).
    placed_by: str | None = None
    z_ft: float | None = None


class MapLiveObject(_Wire):
    x: float
    y: float
    label: str
    stationary: bool
    cameras: list[str]
    track_ids: list[str]
    members: list[MapLiveMember] | None = None
    #: Additive; only emitted when the site pack placed the object.
    placed_by: str | None = None
    z_ft: float | None = None


class MapLiveMemberRef(_Wire):
    camera: str
    track_id: str


class MapLiveFusedObject(_Wire):
    """One tracked object with a stable id (push/objects.py)."""

    id: str
    label: str | None
    #: Layout-map coordinates.
    x: float
    y: float
    z_ft: float | None
    members: list[MapLiveMemberRef]
    #: Unix time the object first appeared.
    since: float


class MapLiveResponse(_Wire):
    t: float
    objects: list[MapLiveObject]
    stale: bool | None = None
    #: Additive: stable-id objects; present only while the live tracker
    #: (site pack installs) is running.
    fused_objects: list[MapLiveFusedObject] | None = None


# --------------------------------------------------------------------------
# /v1/site/objects -- replayed fused objects, in site feet (the pack frame)
# --------------------------------------------------------------------------


class SiteObject(_Wire):
    id: str
    label: str | None
    start: float
    end: float
    cams: list[str]
    #: [t, x_ft, y_ft, z_ft or null, number of cameras] per 0.5 s step.
    points: list[list[float | None]]


class SiteObjectTrack(_Wire):
    camera: str
    track_id: str
    label: str
    object_id: str | None
    #: [t, x_ft, y_ft, z_ft] per placed path point.
    points: list[list[float]]


class SiteObjectsResponse(_Wire):
    after: float
    before: float
    step_s: float
    objects: list[SiteObject]
    tracks: list[SiteObjectTrack]


# --------------------------------------------------------------------------
# /v1/site/model, /v1/site/model/{version}.{ext}, /v1/site/objects/live
# (docs/site-api.md)
# --------------------------------------------------------------------------


class SiteModelFrame(_Wire):
    units: str
    up: str
    north: str
    feet_to_model: str


class SiteModelBounds(_Wire):
    min: list[float]
    max: list[float]


class SiteModelCamera(_Wire):
    name: str
    position_m: list[float]
    direction: list[float]


class SiteModelFile(_Wire):
    format: str
    style: str
    url: str
    bytes: int
    sha256: str


class SiteGeo(_Wire):
    lat: float
    lon: float
    north_offset_deg: float


class SiteModelResponse(_Wire):
    version: str
    source_commit: str | None
    generated: float
    pack_version: str | None
    frame: SiteModelFrame
    bounds_m: SiteModelBounds
    cameras: list[SiteModelCamera]
    files: list[SiteModelFile]
    geo: SiteGeo | None = None


class SiteLiveObject(_Wire):
    id: str
    label: str | None
    x_ft: float
    y_ft: float
    z_ft: float | None
    heading_deg: float | None
    speed_fps: float | None
    stationary: bool
    since: float
    last_seen: float
    age_s: float
    cameras: list[str]
    radius_ft: float | None
    placed_by: str


class SiteLostObject(_Wire):
    id: str
    label: str | None
    x_ft: float
    y_ft: float
    z_ft: float | None
    since: float
    last_seen: float
    lost_at: float
    cameras: list[str]


class SiteLiveResponse(_Wire):
    t: float
    pack_version: str | None
    stale: bool
    objects: list[SiteLiveObject]
    lost: list[SiteLostObject]


# --------------------------------------------------------------------------
# /v1/push/map/track -- plain response_model (every key always present,
# possibly null)
# --------------------------------------------------------------------------


class MapTrackCamera(_Wire):
    x: float
    y: float


class MapTrackResponse(_Wire):
    points_map: list[list[float]]
    camera: MapTrackCamera
    secure_area: dict[str, Any] | None
    aspect: float
    speed_ft_s: float | None
    distance_ft_range: list[float] | None
    #: Additive: "site_pack" | "flat".
    placed_by: str | None = None
    #: Additive: [x_ft, y_ft, z_ft, t] per ok point of a site-packed camera.
    points_site: list[list[float]] | None = None


# --------------------------------------------------------------------------
# /v1/encounters, /v1/encounters/{id} (docs/encounters.md)
# --------------------------------------------------------------------------


class EncounterGeometry(_Wire):
    """Geometry shadow-mode verdict for a member (additive; record-only).
    `verdict` is one of agree | contradict_concurrent | contradict_speed |
    plausible | no_data | missed_link | none."""

    verdict: str
    phrase: str


class EncounterMember(_Wire):
    atom_id: str
    camera: str
    start: float
    end: float | None
    severity: str
    labels: list[str]
    zones: list[str]
    event_ids: list[str]
    sub_labels: list[str]
    link_reason: str
    confidence: float
    first_zone: str = ""
    last_zone: str = ""
    direction: str = ""
    heading_deg: float | None = None
    dir_source: str = ""
    #: Only set when a shadow-mode geometry verdict exists for this member.
    geometry: EncounterGeometry | None = None


class EncounterStop(_Wire):
    """One visit: consecutive same-camera members merged (`encounters/visits.py`).
    `camera` is the raw key; `zone` a display name or null; `end` null while open.

    Additive (2026-11, no `v` bump): `event_id` is the Frigate event id of the
    stop's lead event on this camera (first alert member's first detection,
    else the first member's -- the same rule as `primary_event_id`); `label`
    that event's Frigate label. Both null when unknown (no member carries an
    event id; label not recorded and not implied by a single-label review)."""

    camera: str
    zone: str | None
    start: float
    end: float | None
    event_id: str | None = None
    label: str | None = None


class EncounterSummary(_Wire):
    id: str
    #: Computed at read time ("who + route"), never stored -- `encounters/title.py`.
    title: str
    start: float
    end: float | None
    sealed: bool
    cameras: list[str]
    labels: list[str]
    identities: list[str]
    primary_event_id: str | None
    peak_severity: str
    atom_count: int
    stops: list[EncounterStop]
    #: Notability stamp (`encounters/notability.py`), fixed when the members
    #: last changed; None = never stamped (clients treat that as notable).
    tag: str | None = None
    place: str | None = None
    outcome: str | None = None


class GeometryCount(_Wire):
    link_reason: str
    verdict: str
    n: int


class GeometryFlag(_Wire):
    atom_id: str
    encounter_id: str
    link_reason: str
    verdict: str
    phrase: str
    evaluated_at: float
    detail: dict[str, Any]


class GeometrySummaryResponse(_Wire):
    """`GET /v1/encounters/geometry/summary` (docs/encounters.md "Geometry")."""

    t: float
    mode: str
    days: int
    counts: list[GeometryCount]
    flags: list[GeometryFlag]


class EncountersResponse(_Wire):
    t: float
    encounters: list[EncounterSummary]


class EncounterResponse(_Wire):
    encounter: EncounterSummary
    members: list[EncounterMember]


# --------------------------------------------------------------------------
# /v1/observations (docs/encounters.md "Observations"): a read-only view
# over encounter_members, one row per atom, for callers that want atoms
# directly rather than grouped by encounter.
# --------------------------------------------------------------------------


class Observation(_Wire):
    id: str
    encounter_id: str
    camera: str
    start: float
    end: float | None
    labels: list[str]
    zones: list[str]
    first_zone: str
    last_zone: str
    direction: str
    heading_deg: float | None
    dir_source: str
    severity: str
    event_ids: list[str]
    sub_labels: list[str]
    link_reason: str
    confidence: float


class ObservationsResponse(_Wire):
    t: float
    observations: list[Observation]


class ObservationNeighbours(_Wire):
    prev: Observation | None
    next: Observation | None


class ObservationDetailResponse(_Wire):
    observation: Observation
    encounter: EncounterSummary
    neighbours: ObservationNeighbours


# --------------------------------------------------------------------------
# Camera topology (M2, docs/encounters.md "Camera topology"): adjacency +
# learned/config/default transition stats, for `/v1/topology` and
# `/v1/cameras/{camera}/neighbours`.
# --------------------------------------------------------------------------


class TransitionStatsOut(_Wire):
    p10: float
    p50: float
    p90: float
    samples: int
    source: str


class OverlapStatsOut(_Wire):
    concurrent: int
    samples: int


class TopologyEdge(_Wire):
    a: str
    b: str
    zones: list[str]
    source: str
    transitions: dict[str, dict[str, TransitionStatsOut]]
    overlap: bool
    overlap_source: str
    overlap_stats: OverlapStatsOut


class TopologyResponse(_Wire):
    cameras: list[str]
    edges: list[TopologyEdge]


class NeighbourCamera(_Wire):
    camera: str
    zones: list[str]
    transitions: dict[str, TransitionStatsOut]
    overlap: bool
    overlap_source: str


class CameraNeighboursResponse(_Wire):
    camera: str
    neighbours: list[NeighbourCamera]


# /v1/timeline (M4, docs/encounters.md "Global timeline") -- validate-then-
# return, `_etagged`. Each lane extends `ReelResponse` with the camera name
# and the observations overlaid on it.
# --------------------------------------------------------------------------


class TimelineObservation(_Wire):
    id: str
    start: float
    end: float | None
    encounter_id: str
    labels: list[str]
    direction: str
    severity: str


class TimelineLane(ReelResponse):
    camera: str
    observations: list[TimelineObservation]


class TimelineResponse(_Wire):
    t: float
    window: list[float]
    lanes: list[TimelineLane]
    encounters: list[EncounterSummary]
    truncated: bool


# --------------------------------------------------------------------------
# Suggested continuations (M5, docs/encounters.md "Suggested continuations"):
# GET /v1/observations/{atom_id}/continuations.
# --------------------------------------------------------------------------


class ContinuationFrom(_Wire):
    id: str
    camera: str
    end: float
    direction: str
    last_zone: str
    labels: list[str]
    encounter_id: str


class ContinuationTiming(_Wire):
    source: str
    samples: int
    p50: float | None


class ContinuationSuggestion(_Wire):
    camera: str
    window: list[float]
    score: float
    bucket: str
    why: list[str]
    timing: ContinuationTiming
    observation_id: str | None
    encounter_id: str | None
    start: float | None


class ContinuationsResponse(_Wire):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: ContinuationFrom = Field(alias="from")
    suggestions: list[ContinuationSuggestion]


# --------------------------------------------------------------------------
# /v1/sightings, /v1/sources/{id}/sightings/{key}  (external event sources,
# guide_content's external-sources.md) -- plain `response_model=`.
#
# Every *_url is a Marcellus-relative path; upstream device URLs never
# appear on the wire.
# --------------------------------------------------------------------------


class SpeciesCandidate(_Wire):
    #: A rolled-up label (raccoon, rodent, cat, ...).
    label: str
    #: Probability summed over every SpeciesNet class under `label` (0..1).
    score: float


class SpeciesClass(_Wire):
    #: SpeciesNet's own class name ("northern raccoon", "blank", ...).
    name: str
    score: float


class SightingSpeciesBox(_Wire):
    #: Index into the detail's `boxes`.
    index: int
    verdict: str
    label: str | None
    score: float
    common_name: str
    common_score: float
    candidates: list[SpeciesCandidate] = Field(default_factory=list)
    top_classes: list[SpeciesClass] = Field(default_factory=list)


class SightingSpecies(_Wire):
    """SpeciesNet on the sighting's animal boxes (marcellus, not the source)."""

    #: animal | blank | human | vehicle -- what SpeciesNet makes of the best box.
    verdict: str
    #: Rolled-up label (raccoon, squirrel, rodent, cat, bird, ...); null unless
    #: verdict is animal.
    label: str | None
    #: Summed probability behind `label` (0..1).
    score: float
    #: SpeciesNet's single top class, e.g. "northern raccoon", and its probability.
    common_name: str
    common_score: float
    #: Up to 3 rolled-up labels, best first; `candidates[0]` is `label`.
    candidates: list[SpeciesCandidate] = Field(default_factory=list)
    #: SpeciesNet's own top 3 classes, best first (may include "blank").
    top_classes: list[SpeciesClass] = Field(default_factory=list)
    model: str
    #: `label` is confident enough to name the sighting by (the title uses it).
    named: bool
    #: Detail only: one entry per classified box.
    boxes: list[SightingSpeciesBox] | None = None


class EventSpecies(_Wire):
    """SpeciesNet's second opinion on a Frigate animal event's snapshot box
    (wildlife/events.py). Frigate's own `label` is untouched."""

    #: animal | blank | human | vehicle -- what SpeciesNet makes of the box.
    verdict: str
    #: Rolled-up label; null unless verdict is animal.
    label: str | None
    #: Summed probability behind `label` (0..1).
    score: float
    common_name: str
    common_score: float
    candidates: list[SpeciesCandidate] = Field(default_factory=list)
    top_classes: list[SpeciesClass] = Field(default_factory=list)
    model: str
    #: Frigate's label for the event, as classified.
    frigate_label: str
    #: SpeciesNet's `label` is Frigate's label (mapped to the same vocabulary).
    agrees: bool
    #: The event should go by `label`: SpeciesNet is sure and either agrees or
    #: Frigate's label is not one it may overrule (dogs, by default).
    named: bool


class EventSpeciesResponse(_Wire):
    #: Only the classified events among those asked for.
    species: dict[str, EventSpecies]


class SightingSummary(_Wire):
    id: str  # "<source_id>:<key>"
    source: str
    source_name: str
    # "<who> · <source_name>", e.g. "Animal · Wildlife camera".
    title: str
    tag: str  # notable | background
    has_audio: bool  # any stream has audio
    key: str
    start: float
    end: float | None
    status: str  # pending | complete | failed
    final: bool
    subject: str  # animal | person | vehicle | none | unknown
    subject_conf: float | None
    labels: list[str]
    trigger: str
    is_dark: bool | None
    poster_url: str | None
    clip_url: str | None
    detail_url: str
    #: The recording of `audio_stream`: null until the sighting is final (a
    #: person event loses its audio once classified), and when there is none.
    #: Not always the stream `clip_url` plays: to line sound up with video take
    #: both from one entry of the detail's `streams`. Additive.
    audio_url: str | None = None
    #: Null until marcellus has classified the animal boxes (minutes after).
    species: SightingSpecies | None = None


class SightingsResponse(_Wire):
    sightings: list[SightingSummary]
    # Pass as `before=` for the next (older) page; null = no more rows.
    next_before: float | None


class SightingStreamWire(_Wire):
    name: str
    role: str  # ir | color | unknown
    stills: list[str]
    clip_url: str | None
    has_audio: bool
    #: This stream's own recording, same rules as `SightingSummary.audio_url`.
    #: `audio_time = clip_time + audio_offset_s`, for this stream's clip only.
    audio_url: str | None = None
    audio_offset_s: float = 0.0


class SightingBoxWire(_Wire):
    label: str
    conf: float
    box: list[float]  # normalised [x0, y0, x1, y1]
    still_url: str | None


class AudioHistoryRange(_Wire):
    start: float
    end: float


class AudioChainEntry(_Wire):
    """What was done to the ring over a range (`/audio`: `start`/`end`)."""

    start: float
    end: float
    #: `raw` | `legacy`.
    chain: str
    #: `flac` | `aac`.
    codec: str | None = None
    bit_depth: int | None = None
    highpass_hz: float | None = None
    digital_gain_db: float | None = None
    limiter: bool | None = None
    #: Analog gain in force.
    gain_db: float | None = None


class AudioActivityChainEntry(_Wire):
    """The same, as `/audio/activity` names its times (`start_ts`/`end_ts`)."""

    start_ts: float
    end_ts: float
    chain: str
    codec: str | None = None
    bit_depth: int | None = None
    highpass_hz: float | None = None
    digital_gain_db: float | None = None
    limiter: bool | None = None
    gain_db: float | None = None


class AudioChainChange(_Wire):
    """Where processing switched. Add `level_offset_db` to values before `ts`
    to draw one series."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ts: float
    from_: str = Field(alias="from")
    to: str
    level_offset_db: float | None = None


class AudioHistoryInfo(_Wire):
    available: bool
    #: null when available, else off | lan_only | unsupported | unavailable.
    reason: str | None
    start: float | None
    end: float | None
    ranges: list[AudioHistoryRange]
    #: Longest cut `/audio/history` will make, seconds; 0 when unavailable.
    max_s: float
    #: True when `/audio/activity` can be asked (history available AND the
    #: device has the summary). Additive: absent on older sidecars.
    activity: bool = False
    #: True when `/audio/quality` can be asked (history available AND the
    #: device keeps quality records). Additive.
    quality: bool = False
    #: Bit depth of the newest sound (24 or 16); null when not stated.
    bit_depth: int | None = None
    #: What was done to the ring, per time range; empty when not stated.
    chain: list[AudioChainEntry] = []
    #: Where processing switched; empty when not stated.
    changes: list[AudioChainChange] = []


class AudioActivityBand(_Wire):
    name: str
    lo_hz: float
    hi_hz: float


class AudioActivityResponse(_Wire):
    #: `start` rounded down to a multiple of `step_s`.
    start_ts: float
    step_s: int
    bands: list[AudioActivityBand]
    #: dBFS (full-scale sine = 0), one entry per step per band name; null =
    #: nothing recorded there or not summarised yet. RMS over the step.
    level: dict[str, list[float | None]]
    #: Same shape: the loudest 100 ms frame in the step.
    peak: dict[str, list[float | None]]
    #: Segments in range the device has not summarised yet.
    pending: int
    #: The device's clock when it answered; null if it did not say.
    server_ts: float | None
    #: Processing in force over the asked range (empty when not stated).
    chain: list[AudioActivityChainEntry] = []
    #: Where processing switched. Values before `ts` were left as they were:
    #: add `level_offset_db` to them to draw one series.
    changes: list[AudioChainChange] = []


class AudioQualitySegment(_Wire):
    start_ts: float
    seconds: float | None = None
    samples: int | None = None
    bit_depth: int | None = None
    #: null for audio recorded before the device counted clipping.
    clipped: int | None = None
    peak_dbfs: float | None = None
    lost_s: float | None = None
    overruns: int | None = None
    gain_db: float | None = None
    clock_offset_ms: float | None = None
    clock_synced: bool | None = None


class AudioQualityResponse(_Wire):
    segments: list[AudioQualitySegment]
    clock_ppm: float | None = None
    #: Sums over the range; key names are the device's, values finite numbers.
    totals: dict[str, float]
    server_ts: float | None = None


class AudioQualityHour(_Wire):
    hour_ts: float
    segments: int | None = None
    clipped: int | None = None
    clipped_segments: int | None = None
    peak_dbfs: float | None = None
    lost_s: float | None = None
    overruns: int | None = None
    gain_db: float | None = None
    clock_ppm: float | None = None


class AudioQualityHourlyResponse(_Wire):
    hours: list[AudioQualityHour]


class HumLineWire(_Wire):
    hz: float
    #: Plus or minus this many Hz around `hz`.
    width_hz: float


class SourceAudioResponse(_Wire):
    source: str
    source_name: str
    history: AudioHistoryInfo
    hum: list[HumLineWire]


class SightingDetail(SightingSummary):
    model: str | None
    streams: list[SightingStreamWire]
    boxes: list[SightingBoxWire]


# --------------------------------------------------------------------------
# /v1/people (handoff/sidecar-people-api.md): face clusters as "people".
# --------------------------------------------------------------------------


class Person(_Wire):
    id: int
    #: Generated label for the id ("Alder Wren"): not a name, never sent to Frigate.
    handle: str
    name: str | None
    note: str | None
    followed: bool
    #: `named` | `regular` | `new`.
    familiarity: str
    sightings: int
    #: Distinct local days (caller's `tz`) with a live sighting.
    days: int
    first_seen: float | None
    last_seen: float | None
    last_camera: str | None
    avatar_path: str | None


class PersonDetail(Person):
    #: Sightings by local weekday (Monday first) x hour: 7 rows of 24.
    rhythm: list[list[int]]


class SimilarPerson(Person):
    distance: float


class PeopleResponse(_Wire):
    t: float
    total: int
    people: list[Person]


class SimilarPeopleResponse(_Wire):
    t: float
    people: list[SimilarPerson]


class PersonSighting(_Wire):
    event_id: str
    camera: str
    start: float
    #: The moment of the best face (`best_frame_ts`); may be null.
    face_time: float | None
    distance: float | None
    crop_paths: list[str]


class PersonSightingsResponse(_Wire):
    t: float
    sightings: list[PersonSighting]


class PersonSightingPatchResponse(_Wire):
    #: Null when no live sightings remain.
    person: Person | None


class PeopleOkResponse(_Wire):
    ok: bool


class NotFacePlan(_Wire):
    """What marking a person "not a person" does (faces/not_face.py)."""

    person_id: int
    #: Sightings that become reject examples.
    examples: int
    #: Sightings that look like a real face swept in: re-matched among people.
    rehome: int
    #: Live sightings of other people the new examples would start dropping.
    #: Non-zero = the identity mixes real faces in; detach those first.
    person_sightings_at_risk: int
    #: Named people among those.
    named_at_risk: int
    #: Those sightings, closest first (at most 20): show their faces with
    #: `/v1/faces/{event_id}/0.jpg` so the person can spot real faces.
    at_risk_event_ids: list[str]


class NotFaceMarkResponse(_Wire):
    ok: bool
    plan: NotFacePlan


class NotFaceMarked(_Wire):
    person_id: int
    marked_at: float
    examples: int
    #: Event of the best crop: `/v1/faces/{avatar_event_id}/0.jpg`. Null with no crop.
    avatar_event_id: str | None


class NotFaceListResponse(_Wire):
    t: float
    marked: list[NotFaceMarked]


class MergeSuggestion(_Wire):
    #: Full Person wires (2+). Merge every member except `survivor` into it.
    members: list[Person]
    #: The member to keep: for a named match, the named one; else most sightings.
    survivor: int
    #: Two members were seen on one camera within minutes of each other.
    same_visit: bool
    #: Widest centroid cosine distance in the suggestion.
    max_distance: float


class MergeSuggestionsResponse(_Wire):
    threshold: float
    suggestions: list[MergeSuggestion]


class MergeDismissResponse(_Wire):
    ok: bool
    #: Pairs recorded (all pairs among the ids, including already-known ones).
    dismissed: int


class EncounterWithPeople(EncounterSummary):
    #: Live persons recognized on the encounter's member events (named first,
    #: then most days, then id); [] when none or face_enrich is off.
    people: list[Person]


class EncountersPeopleResponse(_Wire):
    t: float
    encounters: list[EncounterWithPeople]


class EncounterPeopleResponse(_Wire):
    encounter: EncounterWithPeople
    members: list[EncounterMember]


class PersonForEventResponse(_Wire):
    person: Person | None


class EventPersonEntry(_Wire):
    event_id: str
    #: Cluster id of the live person recognized on this event, else null.
    person: int | None
    #: This event's own face crop path, else null (always null when `person` is).
    crop: str | None


class PeopleByEventsResponse(_Wire):
    t: float
    #: Distinct persons referenced in `events`, ordered named-first, most days, id.
    people: list[Person]
    #: Exactly one entry per distinct requested id, in request order.
    events: list[EventPersonEntry]


# --------------------------------------------------------------------------
# /v1/inbox, /v1/events/{id}/label, /v1/labels, /v1/missed  (routes/review_v1.py)
#
# Boxes everywhere below are [x, y, w, h], normalised 0-1, origin top-left,
# in the displayed orientation of the frame they were drawn on.
# --------------------------------------------------------------------------

ReviewState = Literal["pending", "kept", "discarded"]
ReasonCode = Literal["phone", "missed", "rare", "borderline", "coverage", "lookalike"]
PlusStatus = Literal["none", "off", "not_sent", "queued"]


class PlusOutcome(_Wire):
    """What a verdict or label did about Frigate+. `none`: nothing asked for
    or the verdict needs no upload; `off`: Frigate+ isn't configured;
    `not_sent`: refused, `reason` says why; `queued`: sends in `send_in_s`."""

    status: PlusStatus
    reason: str | None
    send_in_s: int | None
    #: Frames queued (missed-detection visits only).
    frames: int | None


class InboxReason(_Wire):
    code: ReasonCode
    text: str


class InboxFrame(_Wire):
    #: Missed-detection frame id (`/v1/missed/frames/{id}/frame.jpg`).
    id: int
    t: float
    #: Seconds after the visit's start.
    offset_s: float
    box: list[float]
    det_score: float


class InboxItem(_Wire):
    key: str  # "event:<id>" | "visit:<int>"
    kind: Literal["event", "visit"]
    camera: str
    label: str
    start: float
    end: float | None
    light: Literal["day", "twilight", "night"]
    reasons: list[InboxReason]
    priority: float
    score: float | None
    threshold: float | None
    box: list[float] | None
    event_id: str | None
    has_clip: bool
    visit_id: int | None
    #: Up to 4 for a visit, strongest first; empty for an event.
    frames: list[InboxFrame]
    #: Always null in the list.
    verdict: None = None


class OutboxSummary(_Wire):
    queued: int
    next_send_in_s: int | None
    errors: int
    sent_30d: int


class InboxResponse(_Wire):
    t: float
    items: list[InboxItem]
    budget: int
    done_today: int
    candidates: int
    by_reason: dict[str, int]
    outbox: OutboxSummary


class InboxVerdictResponse(_Wire):
    t: float
    key: str
    verdict: Literal["tp", "fp", "wrong", "skip"]
    #: Until when `/v1/inbox/undo` can still stop the upload; null when
    #: nothing was queued.
    undo_until: float | None
    plus: PlusOutcome
    done_today: int
    budget: int


class InboxUndoResponse(_Wire):
    t: float
    key: str
    undone: bool
    #: Why not: the upload already left.
    reason: Literal["already_sent"] | None
    done_today: int


class EventLabelResponse(_Wire):
    t: float
    event_id: str
    label: Literal["tp", "fp", "skip"]
    correct_label: str | None
    labeled_at: float
    source: Literal["inbox", "triage"]
    #: The label this replaced, if any.
    before: str | None
    undo_until: float | None
    plus: PlusOutcome


class EventLabelClearResponse(_Wire):
    t: float
    event_id: str
    #: A label was removed (any queued upload is cancelled either way).
    cleared: bool


class EventLabelEntry(_Wire):
    label: Literal["tp", "fp", "skip"]
    correct_label: str | None
    labeled_at: float
    source: Literal["inbox", "triage"]
    #: Latest Frigate+ upload for the event, if any.
    plus_status: Literal["queued", "sent", "error"] | None


class LabelsResponse(_Wire):
    t: float
    #: Only events that have a label.
    labels: dict[str, EventLabelEntry]


class MissedFrame(_Wire):
    id: int
    t: float
    offset_s: float
    box: list[float]
    det_score: float
    #: Null when the classifier has no specific opinion.
    species: SightingSpecies | None
    has_crop: bool
    has_frame: bool
    plus_status: Literal["queued", "sent", "error"] | None


class MissedVisit(_Wire):
    id: int
    camera: str
    start: float
    end: float
    hits: int
    review: ReviewState
    reviewed_at: float | None
    #: The vote winner across the visit's frames, same shape as sightings.
    species: SightingSpecies | None
    #: Frames of this visit sent to Frigate+.
    plus_sent: int
    #: Lists: up to 12, the strongest, in time order. Detail: all of them.
    frames: list[MissedFrame]


class MissedResponse(_Wire):
    t: float
    next_before: float | None
    visits: list[MissedVisit]


class MissedVisitResponse(MissedVisit):
    """One visit (every frame), plus the server's `t`."""

    t: float


class MissedCameraSummary(_Wire):
    camera: str
    frigate_events: int
    visits: int
    pending: int
    kept: int
    discarded: int
    #: kept / (kept + frigate_events); null until something was kept or caught.
    missed_share: float | None


class MissedSummaryResponse(_Wire):
    t: float
    days: float
    cameras: list[MissedCameraSummary]
    last_run: float | None
