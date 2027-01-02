# Podcast App

A web application for creating podcasts, containing both an API and a user
interface, with background workers for media processing.

## Server installation

See [INSTALL.md](INSTALL.md) for release installation, external PostgreSQL/Redis
networking, S3 configuration, systemd, Nginx/HTTPS, and upgrades. Releases support
`linux/amd64` and `linux/arm64`.

## Development

### Prerequisites

- Python 3.14 and uv for the source checkout.
- Docker Engine/Desktop with Compose and Buildx for the local container stack.
- An existing S3-compatible bucket and its credentials.
- Node.js 22 or newer for the frontend tests.

The local Compose stack starts its own PostgreSQL and Redis. Production connects
to externally managed services instead.

### Local Docker quick start

From the repository root:

```sh
make install
cp .env.template .env
make secrets
```

Edit `.env` to configure your real S3 endpoint, region, bucket and credentials.
Keep the HTTP development URLs and `AUTH_COOKIE_SECURE=false` for local use.
Then start web, workers, PostgreSQL and Redis:

```sh
make run-in-docker
```

Open [http://localhost:8003](http://localhost:8003). Application data stays under
`.data`; the database password must match the role initialized in an existing
PostgreSQL data directory.

### Source cookies

Some sources require an authenticated session. Export cookies for the source
as a UTF-8 **Netscape cookies.txt** file, open **My Profile**, and upload the
file for that source. Uploading another file replaces the current one. Existing
episodes use the current file when downloaded. A file linked to an episode
cannot be deleted until the linked episodes are removed.

To prepare the file, sign in to the source in a browser and use a trusted
cookie-export tool that supports the Netscape cookies.txt format. Export only
the source's cookies to a text file; a browser cookie database or JSON export
is not the required format. In the profile, select the file under the matching
source and choose **Upload**.

For YouTube, follow yt-dlp's [cookie export instructions](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies):
use a separate private browser session, sign in, close the YouTube tab, export
the cookies in Netscape format, and close that private session. YouTube rotates
cookies, so repeat the export if the session expires. See the [yt-dlp FAQ](https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp)
for more about exporting cookies.

Cookie files contain account session credentials. Keep them private, export only
the cookies needed for the source, and do not commit them to the repository.

### Secret setup

`make secrets` fills empty or missing `APP_SECRET_KEY`, `SENS_DATA_ENCRYPT_KEY`,
`DB_PASSWORD` and `ADMIN_PASSWORD`, sets `.env` permissions to `600`, and prints
only the names it generated. Existing values survive repeated runs. For an
existing database, set its real password before running this command.

The command uses `src.cli.generate_secrets`. To target a different dotenv file:

```sh
uv run python -m src.cli.generate_secrets --env-file /path/to/development.env
```

### Run from source

Provide PostgreSQL and Redis reachable from your host and configure their
addresses in `.env`. Install `ffmpeg` and `ffprobe` on the host for media jobs
(the Docker image already includes them). Start web and worker in separate terminals:

```sh
make run
make run-worker
```

### Quality checks

```sh
make format
make lint
make test-in-docker
make test-frontend
```

Functional tests require the explicit, separate `TEST_DB_NAME`; use a dedicated
test database rather than the application's database. Test PostgreSQL roles
need permission to create the isolated database. `make test` runs the backend
suite against host-accessible dependencies.

### Dependency constraints

As of December 2026, `aioboto3` 15.5.0 requires `aiobotocore` 2.25.1,
which limits the boto3/botocore stack, multidict, python-dateutil and wrapt
to older major or minor versions. SQLAdmin 0.33.0 requires WTForms below 3.3.
Revisit these transitive constraints when upgrading their parent packages.

## Local platform verification

For local checks, use `.github/ci.env` explicitly; no production `.env` is needed.
The database fixture creates a separate `TEST_DB_NAME` database and needs a
CI-only PostgreSQL role with `CREATEDB`. Infrastructure data defaults to `.data`;
set `PODCAST_DATA_DIR` to a disposable absolute directory for an isolated run.

```sh
APP_PLATFORM=linux/arm64 make build-platform
APP_PLATFORM=linux/arm64 make check-platform
```

Repeat the last two commands with `linux/amd64`. The platform check verifies the
actual loaded image architectures and media tools, starts PostgreSQL/Redis,
and runs the backend suite without rebuilding images. Tear down that test stack
with `docker compose --env-file .github/ci.env --profile test down`. Running images
for a different host architecture requires locally configured QEMU/binfmt support.
Release image builds use native runners for each architecture.

## CI/CD

- `tests.yaml` runs on AMD64 for PRs targeting `main`, pushes to `main`,
  and as a prerequisite for releases. It builds the service and test images,
  runs Black/Ruff/mypy and the backend and frontend suites, and validates shell
  syntax and production configuration.
- The AMD64 job smoke-tests migrations, web and worker readiness, and
  synthetic MP3 encoding/probing with the test settings in `.github/ci.env`.
  The S3 values are placeholders for local infrastructure checks.
- Version tags such as `1.2.3` build AMD64 and ARM64 service images on native
  runners after the AMD64 checks pass. The release workflow publishes each
  platform to GHCR by digest, combines both digests into the version and
  `latest` manifests, and verifies both manifests before creating the GitHub
  Release or deploying.
- Docker build records are disabled in CI. The release workflow uploads
  short-lived image digests and the deployment kit for downstream jobs.
- Releases include the deployment kit and `release-metadata.json`.
- See [automatic deployment](INSTALL.md#automatic-deployment) for server
  configuration and SSH secrets. Ordinary CI checks receive no production secrets.

### Manual dev builds

In GitHub Actions, open **Release**, select **Run workflow**, and choose the
branch to build. The workflow takes the issue number from a branch such as
`feature/27-first-install-fixes` or `bugfix/27-audio`. Set `issue_id` explicitly
to override that number or to build a branch with a different name.

After checks pass, the workflow publishes `X.Y.Z-dev-<issue-id>-YYYYMMDDThh-mm-ss`
to GHCR with both `linux/amd64` and `linux/arm64`. It uses the highest existing
`X.Y.Z` Git tag and the time in `Europe/Moscow` when the run prepares the tag.
The timestamp uses hyphens because GHCR disallows colons inside tags. GitHub Releases,
the `latest` tag, and production deployment run on version-tag pushes.

### Trivy scans

`scan.yaml` runs Trivy on PRs targeting `main`, pushes to `main`, and the
weekly schedule. The filesystem scan checks dependencies, including development
dependencies in `uv.lock`, and misconfigurations. The image scan checks OS and
language packages in the `linux/amd64` build of the `service` target.
The `trivy-fs` and `trivy-image` JSON artifacts are retained for 60 days. Trivy
prints a table from each uploaded report and fails the job on LOW, MEDIUM, HIGH,
or CRITICAL findings, including unfixed vulnerabilities.

CI verifies the pinned Trivy 0.76.2 binary against the release checksum before
extraction. [Official release](https://github.com/aquasecurity/trivy/releases/tag/v0.76.2)

The filesystem scan uses the binary's embedded checks. The runner still
fetches the vulnerability database, and Alpine packages are fetched during the
image build, so scan results can change between runs. The upstream
advisory documents the earlier compromise of release and action tags.
[Trivy security advisory](https://github.com/aquasecurity/trivy/security/advisories/GHSA-69fq-xp46-6x23)

#### Image scan exception for pip's setuptools SBOM

Both inspected service images use Python 3.14.11 on Alpine 3.25. The bundled
`ensurepip` wheel and installed pip 26.3 list `setuptools` 70.3.0 in
`pip/_vendor/bom.cdx.json`. Inspection on AMD64 and ARM64 found only pip's
vendored `pkg_resources` from setuptools and confirmed that setuptools is
absent as an installed or importable package. [pip vendoring notes](https://github.com/pypa/pip/blob/26.3/src/pip/_vendor/README.rst)

The three advisories cover `PackageIndex`, source distribution manifest
handling on macOS, and legacy wheel installation on Windows.
[CVE-2025-47273](https://github.com/advisories/GHSA-5rjg-fvgr-3xxf),
[CVE-2026-59890](https://github.com/pypa/setuptools/security/advisories/GHSA-h35f-9h28-mq5c),
[GHSA-xmj3-9gf7-h52w](https://github.com/pypa/setuptools/security/advisories/GHSA-xmj3-9gf7-h52w)

The image-only policy in `.github/scan/trivy-image-ignore.rego` matches those
three IDs for the exact version, PURL and BOM reference, with an empty package
path and a verified Python base layer DiffID. The multi-platform Python base
image is pinned by digest in `Dockerfile`; review updates to receive security
fixes. A finding in a new layer remains visible. Reinspect the wheel and
installed files when updating the Python base image or pip. The filesystem scan checks the development dependency
through `uv.lock`.
