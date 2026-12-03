# Marcellus

A companion server ("sidecar") for [Frigate NVR](https://github.com/blakeblackshear/frigate): scrub
cache, push notifications, triage and analysis pages, face pipeline.

It adds:

- **Triage UI** for labeling tracked-object events as true-positive / false-positive
  / skip, with snapshots, video clips, and zone overlays. Labels go into a
  sidecar SQLite DB; Frigate's own DB is opened read-only.
- **Read-only analysis** over Frigate's database (score histograms, motion rate,
  FPS budget vs detector capacity, zone hit counts, annotation offset
  diagnostics, etc.), available as a CLI and as JSON HTTP endpoints.
- **Scrub-cache** (`/v1/scrub`): a uniform-cadence sprite-sheet cache generated
  from real recording segments, so clients get a predictable, gap-free timeline.
- **Reverse proxy** to Frigate's authenticated origin, so a client can hold a
  single base URL.
- **Push notifications** (`/v1/push`): subscribes to Frigate's `frigate/reviews`
  MQTT topic and routes each event through the **attention ladder**, deciding
  whether it becomes an APNs card, a Live Activity, or just a logged decision.
  Off by default.

Elsinore works with Frigate alone; Marcellus is optional and unlocks alerts and
Live Activities, Encounters, the scrub reel and People.

Runs as a single Docker container next to Frigate, bind-mounting Frigate's
`config.yml` and `frigate.db` read-only and writing its own SQLite DB.

Actively developed and running in production alongside one Frigate
deployment (0.17 until early November 2026, 0.18.2 since), with the Elsinore iOS app as its main client (Marcellus is optional
for Elsinore). It is still a
single-deployment project at heart, so expect portability rough edges.

### Tested Frigate versions

| Frigate | Fixture tests (CI) | Verified on a live server |
|---|---|---|
| 0.17.2 | yes | yes, ran in production until the 0.18 upgrade |
| 0.18.2 | yes | yes, runs in production (build 0.18.2-cfa08c5, several weeks as of 2026-12-03) |

Marcellus reads Frigate's database and API directly. CI runs its read paths and
API calls against schema and route fixtures generated from each release's
upstream source. What each release changed, and what Marcellus depends on, is in
[docs/frigate-compatibility.md](docs/frigate-compatibility.md).

## Quick install

```sh
curl -fsSL https://raw.githubusercontent.com/helicopterrun/marcellus/v0.6.0/install.sh | sudo bash
```

The script, its compose file, the image (`:0.6`) and the bare-metal wheel all
come from that one release (`v0.6.0`), not from `main`. It uses Docker when
available, otherwise a venv plus systemd unit (no git needed). On Docker it
finds Frigate's config, database and recordings folders (from a running Frigate
container or common locations), checks them, and only then starts Marcellus;
piped from `curl` it cannot ask, so it uses what it detected and otherwise
stops and tells you which `FRIGATE_CONFIG`, `FRIGATE_DB_DIR` and
`FRIGATE_RECORDINGS` to pass. To be asked instead, download `install.sh` and run
`sudo bash install.sh`. Re-run it to upgrade. Requirements, manual Docker
Compose and systemd installs, and upgrade notes are in the
[deployment guide](https://helicopterrun.github.io/marcellus/guide/deployment/).
Afterwards, `fsc doctor` checks the install and prints a one-line fix for
anything wrong ([Check your install](https://helicopterrun.github.io/marcellus/guide/check-your-install/)).

Note: v0.3.0 was published as `ghcr.io/helicopterrun/frigate-sidecar` before the
rename. That image is frozen at 0.3; the current image is
`ghcr.io/helicopterrun/marcellus`. Marcellus is not published to PyPI: install
with Docker or `install.sh`.

### Face recognition in Docker

The default image omits the optional face-recognition packages. For People and
identity clustering, use the `-full` image (`ghcr.io/helicopterrun/marcellus:0.6-full`,
amd64 only; the model downloads on first use). See
[Docker image variants](docs/deployment.md#docker-image-variants).

### Verify the image

Release images (`ghcr.io/helicopterrun/marcellus`) are multi-arch (amd64 and
arm64) and signed keylessly with [cosign](https://github.com/sigstore/cosign)
by the release workflow. Signing starts with v0.4.0; earlier images are unsigned.

```sh
cosign verify ghcr.io/helicopterrun/marcellus:0.6 \
  --certificate-identity-regexp '^https://github.com/helicopterrun/marcellus/\.github/workflows/release\.yml@refs/tags/v' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Documentation

- [Documentation site](https://helicopterrun.github.io/marcellus/)
- [User guide](https://helicopterrun.github.io/marcellus/guide/welcome/): setup,
  authentication, configuration, CLI, and every page and feature. The same
  guide ships inside the app.
- [Reference](https://helicopterrun.github.io/marcellus/reference/scrub-cache-and-proxy-spec/):
  design specs for the scrub cache and proxy API, push notifications, the
  attention ladder, and encounters. These are design notes and may lag the code.

## Privacy

Marcellus runs on your own hardware. Push notifications are off by default; when
on, alert text and camera/zone names pass through a small relay on their way to
Apple, and nothing else leaves your network. Exactly what is sent is listed in
[What leaves your network](https://helicopterrun.github.io/marcellus/guide/privacy/).

## License

MIT, see [LICENSE](LICENSE).

Marcellus is an independent project and is not affiliated with or endorsed by
Frigate, Inc. Frigate is a trademark of Frigate, Inc.
