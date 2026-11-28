# Recorded answers for release 0.2.0

What PyPI and GitHub Container Registry answered, with no sign-in, for Mendari 0.2.0 on
2026-11-28. `tests/test_verify_release.py` gives them to `scripts/verify_release.py` in place of
the network, so that the script is tested on what the services really send.

| File | The answer to |
|---|---|
| `pypi.json` | `GET https://pypi.org/pypi/mendari/0.2.0/json`, keeping `urls` whole and, of `info`, the name, the version and whether it is yanked. The rest (the README text, the links, the owner's account name) is left out. |
| `provenance-wheel.json`, `provenance-sdist.json` | `GET https://pypi.org/integrity/mendari/0.2.0/<file>/provenance`, as served. |
| `index.json` | `GET https://ghcr.io/v2/mendari-hq/mendari-engine/manifests/v0.2.0`, byte for byte: its sha256 is the image's digest, `8e6168d9…403d`. |
| `index-sources.json` | The same for `v0.2.0-sources`: `259af797…17a8`. |
| `attestation-amd64.json`, `attestation-arm64.json` | The two manifests that index names beside its images, each fetched by its digest: BuildKit's SBOM and provenance of one architecture. |

The registry files have no newline at their end and must keep none: the tests check each
against its digest. 0.2.0 was published before images were signed, so nothing here is a
signature. The tests make a signed release from these same answers, with what `cosign` prints
written after its real output for a signed image.
