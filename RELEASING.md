# Releasing splunk-opentelemetry

How to release a new version of the `splunk-opentelemetry` project:

## Version and tag formats

Stable releases use the same version number everywhere except that Git tags and
Docker image tags include a leading `v`:

- Git tag / Docker tag: `vX.Y.Z` (for example, `v3.4.5`)
- PyPI package version: `X.Y.Z` (for example, `3.4.5`)

Prereleases use SemVer-style Git and Docker tags, but PyPI package versions must
use the PEP 440 form:

| Release phase | Git tag / Docker tag | PyPI package version |
| --- | --- | --- |
| Alpha | `vX.Y.Z-alpha.N` | `X.Y.ZaN` |
| Beta | `vX.Y.Z-beta.N` | `X.Y.ZbN` |
| Release candidate | `vX.Y.Z-rc.N` | `X.Y.ZrcN` |

For example, `v3.4.5-rc.1` maps to the PyPI package version `3.4.5rc1`.
Prerelease number `N` may be `0` or a positive integer, but must not include
leading zeroes.

Before publishing Docker images, the release script verifies that these package
version sources all match the derived PyPI version:

- `src/splunk_otel/__about__.py`
- `docker/requirements.txt`
- the published `splunk-opentelemetry` package on PyPI

Prerelease Docker images are published only under their exact prerelease tags.
They do not update `latest`, `vX`, `latest-secureapp`, or `vX-secureapp`.

### One-time local Docker setup

The Docker image preflight requires a Buildx builder that supports
`linux/amd64` and `linux/arm64`. Docker Desktop usually configures this support
automatically. Check the selected builder with:

```
docker buildx inspect --bootstrap
```

If an AMD64 Linux host does not list ARM64 support, configure it once:

```
docker run --privileged --rm tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0 --install arm64
docker buildx create --driver docker-container --name splunk-python-multiarch --use
docker buildx inspect --bootstrap
```

These setup commands are not part of each release.

## Stable release process

Use this process for stable releases such as `v3.4.5`:

1) Create a new branch from `main`
2) Bump upstream dependency versions in `pyproject.toml` and `docker/requirements.txt`
    - update otel dependencies to the latest versions, e.g.:
        - `"opentelemetry-exporter-otlp-proto-http==1.36.0"`
        - `"opentelemetry-instrumentation==0.57b0"`
    - check the latest [`opentelemetry-opamp-client` version on PyPI](https://pypi.org/project/opentelemetry-opamp-client/)
      separately for every release; the OpAMP client has its own release schedule and version number
    - review the OpAMP client release notes in the
      [upstream contrib releases](https://github.com/open-telemetry/opentelemetry-python-contrib/releases),
      update its exact pin in `pyproject.toml` when a newer compatible version is available, and record any
      decision to defer an update in the release PR
    - after updating the OpAMP client, run its end-to-end test before merging the release PR:
        ```
        oteltest tests/integration/opamp_effective_config.py
        ```
    - remove instrumentations that upstream no longer publishes
3) Bump our version in `src/splunk_otel/__about__.py`
4) Update additional version string locations
    - `tests/integration/lib.py` # upstream instrumentation version used by integration tests
    - `docker/requirements.txt` # package version used by the operator init image
    - `docker/example-instrumentation.yaml` # example operator image tag
5) Build both operator images to check that the release dependencies install successfully on all supported Python
   versions, on AMD64 and ARM64:
    ```
    ./docker/check-release-images.sh
    ```
6) Add a new entry in CHANGELOG.md
7) Commit the changes with a message like "Bump version to 3.4.5"
    - you may want to use multiple commits for clarity, e.g.:
        - bump dependency versions
        - bump our version in `__about__.py`
        - update additional version string locations
        - update CHANGELOG.md
8) Smoke test the local changes before releasing:
    ```
    SPLUNK_ACCESS_TOKEN=<token> ./tests/smoke/smoke-test-package.sh
    oteltest tests/integration/otel_profile.py
    ```
    Confirm that traces for the printed service appear in APM.
9) Push the changes to the Github Splunk OTel Python repo
10) Open a PR and merge after approval
11) Navigate to the GitLab mirror and verify that the mirror has pulled the version you just merged by checking the
    version number in the `__about__.py` file
12) When ready to release, create a new `vX.Y.Z` tag like `v3.4.5` on main in GitLab
    - this starts the release pipeline; build and checksum signing run automatically, and PyPI publish is manual
13) Monitor the release pipeline in GitLab
    - wait for the build and checksum signing jobs to complete successfully
    - run the manual deploy job to publish the package to PyPI
    - confirm the Docker image publish job completes successfully
14) Export `SPLUNK_ACCESS_TOKEN` and smoke test the published package version and
    image tag. The image script resolves the tag to a digest before pulling.
    Both scripts check the installed version.
    ```
    release_version=3.4.5
    release_tag="v$release_version"
    ./tests/smoke/smoke-test-package.sh --pypi "$release_version"
    ./tests/smoke/smoke-test-docker-image.sh --tag "$release_tag" --platform linux/amd64
    ./tests/smoke/smoke-test-docker-image.sh --tag "$release_tag" --platform linux/arm64
    ./tests/smoke/smoke-test-docker-image.sh --tag "$release_tag" --secureapp --platform linux/amd64
    ./tests/smoke/smoke-test-docker-image.sh --tag "$release_tag" --secureapp --platform linux/arm64
    ```
    Each smoke test passes once traces for the printed service appear in the
    specified APM realm.
15) Navigate to Pipelines in the GitLab repo, click the download button for the signing job that just ran,
    and select the 'checksum-signing-job' artifact
    - this will download a tarball containing the package files, `checksums.txt`, and `checksums.txt.asc`
16) Generate the release metadata file from the repository root with the release commit checked out
    - with your local virtualenv active and the local package installed, run
      `python tools/generate_metadata.py`
    - alternatively, run `hatch run python tools/generate_metadata.py`
    - either command creates `splunk-otel-python-metadata.yaml` for upload as a GitHub Release asset
17) Navigate to the Splunk OTel Python repo and create a New Release
    - create a new tag on publish with the tag name you created in step 12
    - set the title to that tag name (e.g. `v2.7.0`)
    - unpack the tarball from step 15 and drag its contents and `splunk-otel-python-metadata.yaml` onto the attachments
      section of the New Release page
    - Leave the defaults selected and click Publish
18) Update the metadata used by the Python requirements documentation
    - after publishing the GitHub release with `splunk-otel-python-metadata.yaml` attached, run the
      [Update metadata files for APM workflow](https://github.com/splunk/o11y-gdi-metadata/actions/workflows/update-metadata.yaml)
      on `main`, using **Run workflow** or:
        ```
        gh workflow run update-metadata.yaml --repo splunk/o11y-gdi-metadata --ref main
        ```
    - the workflow copies the release metadata into [o11y-gdi-metadata](https://github.com/splunk/o11y-gdi-metadata)
      and opens a PR; it checks all four language agents
    - find the PR titled `Update splunk-otel-python version to vX.Y.Z`; if a PR for that version already exists,
      the workflow skips creating another
    - check that `apm/splunk-otel-python/version` contains the release tag and
      `apm/splunk-otel-python/metadata.yaml` matches the metadata asset uploaded to the release
    - have the PR reviewed and merged so the new metadata reaches the metadata repo's `main` branch
    - after merging, close older Python metadata update PRs so they cannot replace the new metadata with old data

## Prerelease Docker image process

Use this process when publishing prerelease Docker images such as
`v3.4.5-rc.1`:

1) Create a branch from `main`
2) Set `src/splunk_otel/__about__.py` to the PEP 440 package version
    - for example, use `3.4.5rc1` for Git tag `v3.4.5-rc.1`
3) Update `docker/requirements.txt` to pin the same package version
    - for example, `splunk-opentelemetry==3.4.5rc1`
4) Update other release references if needed, such as `CHANGELOG.md`,
   `tests/integration/lib.py`, or `docker/example-instrumentation.yaml`
5) Publish the prerelease package to PyPI
6) Create a protected GitLab tag using the matching prerelease tag format
    - allowed formats are `vX.Y.Z-alpha.N`, `vX.Y.Z-beta.N`, and `vX.Y.Z-rc.N`
7) Confirm the Docker image publish job completes successfully
8) Smoke test the published prerelease using its PyPI version and matching Docker
   tag. For example, pass `--pypi 3.4.5rc1` to `smoke-test-package.sh` and
   `--tag v3.4.5-rc.1` to `smoke-test-docker-image.sh`.
   Confirm that traces for each printed service appear in APM.
