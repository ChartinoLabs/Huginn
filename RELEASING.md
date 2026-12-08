# Releasing Huginn

This document describes how to cut a new release of Huginn (`huginn-framework` on PyPI).

## Prerequisites

- You can merge pull requests into `main` and push tags to the repository
- [uv](https://docs.astral.sh/uv/) is installed locally
- [gh](https://cli.github.com/) is installed and authenticated (optional, for opening the PR and watching runs)

## How a Release Works

- **Version:** [hatch-vcs](https://github.com/ofek/hatch-vcs) derives the version from the git tag. There is no hardcoded version in `pyproject.toml`; the build writes it to `src/huginn/_version.py`.
- **Changelog:** [towncrier](https://towncrier.readthedocs.io/) compiles the fragments in `changes/` into `CHANGELOG.md` (see `changes/README.md`).
- **Publishing:** pushing a `vX.Y.Z` tag runs `.github/workflows/release.yaml`, which tests, builds, creates the GitHub Release and publishes to PyPI.

## Step-by-Step Release Procedure

### 1. Choose the Version

Check that `changes/` holds pending fragments. If it has none besides `README.md`, there is nothing to release.

```shell
git checkout main
git pull
ls changes/
```

Pick the next version with [semver](https://semver.org/). Any `.breaking` fragment means a breaking release; while Huginn is below 1.0, that is a minor bump (for example 0.7.0 to 0.8.0).

### 2. Preview the Changelog (Optional)

```shell
uv run towncrier build --draft --version X.Y.Z
```

### 3. Compile the Changelog on a Release Branch

```shell
git checkout -b release/vX.Y.Z
uv run towncrier build --version X.Y.Z --yes
```

This adds a `## X.Y.Z - YYYY-MM-DD` section to `CHANGELOG.md` and deletes the consumed fragments.

### 4. Review the Generated Entry

Open `CHANGELOG.md` and check that:

- All expected changes are listed under the right headings
- The descriptions are accurate and user-facing
- The PR links are correct

### 5. Open and Merge the Release PR

```shell
git add CHANGELOG.md changes/
git commit -m "Release vX.Y.Z"
git push -u origin release/vX.Y.Z
gh pr create --title "Release vX.Y.Z" --body "Compile the changelog for vX.Y.Z with towncrier and remove the consumed fragments."
```

The `check-changelog-fragment` job fails on the release PR, because the PR removes fragments and adds none. That failure is expected. Every other check must pass before you merge.

Squash-merge the PR into `main`.

### 6. Wait for CI on `main`

The merge commit runs the CI workflow on `main`. Do **not** tag until it is green.

```shell
gh run list --branch main --workflow CI --limit 1
```

### 7. Tag the Merge Commit and Push the Tag

```shell
git checkout main
git pull
git tag -a vX.Y.Z -m "vX.Y.Z"
git push origin vX.Y.Z
```

The tag must match `vX.Y.Z` exactly (for example `v0.8.0`). Pre-release suffixes such as `v0.8.0rc1` are rejected.

### 8. Monitor the Release Workflow

The tag runs `release.yaml`, which:

1. **Validates the tag** against `v<MAJOR>.<MINOR>.<PATCH>`
2. **Runs the unit tests** on Python 3.11, 3.12 and 3.13
3. **Builds the package** with `uv build` and checks that the built version matches the tag
4. **Creates the GitHub Release**, using the tag's section of `CHANGELOG.md` as the release notes
5. **Publishes to PyPI** in the `pypi` environment, using [trusted publishing](https://docs.pypi.org/trusted-publishers/) (OIDC) through `pypa/gh-action-pypi-publish`. No API token is stored in the repository.

```shell
gh run list --workflow release.yaml --limit 1
gh run watch
```

Then confirm the new version is on [PyPI](https://pypi.org/project/huginn-framework/) and on the repository's Releases page.

### 9. Update Downstream Projects

Projects that depend on Huginn pick up a new version only when they change their pin or lock file. Update those you maintain, for example [huginn-plugin-default-html-reporter](https://github.com/ChartinoLabs/huginn-plugin-default-html-reporter), with `uv lock --upgrade-package huginn-framework` (and the version specifier in `pyproject.toml` when the release is breaking).

## Troubleshooting

### CI fails on `main` after the merge

Fix the problem in a new PR and merge it. Tag only a commit on `main` whose CI is green, and make sure the release commit is an ancestor of it.

### "Tag version does not match package version"

hatch-vcs computed a different version than the tag. Check that:

- The tag follows the `vX.Y.Z` format
- The tag points at the intended commit on `main`
- No other tag points at the same commit

To retry, delete the tag locally and on the remote (`git push origin :refs/tags/vX.Y.Z`), fix the cause, and tag again. This is safe only while nothing has been published to PyPI.

### The GitHub Release says "No changelog entry found"

The release job looks for a `## X.Y.Z ` heading in `CHANGELOG.md`. Check that the release PR was merged before tagging and that the heading matches the tag version. Edit the release notes on the Releases page to fix an existing release.

### PyPI publishing fails

The GitHub Release is created before the PyPI upload, so it can exist even when publishing failed. Check the `publish` job log. A trusted-publishing error usually means the PyPI project's trusted publisher no longer matches this repository, the `release.yaml` workflow or the `pypi` environment. Fix that on PyPI, then re-run the failed jobs from the Actions tab. PyPI never accepts the same version twice, so if a file was already uploaded, release a new patch version instead.
