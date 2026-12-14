# Update dependency

A composite GitHub Action that keeps a dependency pinned in a Dockerfile up to date.
It looks up the latest release of an upstream GitHub repository and, if it is newer
than the version pinned in a line such as

```dockerfile
ARG SOFIA_VERSION="v1.13.17"
```

it bumps that line and opens a pull request, using
[Quantum-Electronic-Devices/create-pull-request](https://github.com/Quantum-Electronic-Devices/create-pull-request).
It keeps **one** pull request per `branch`: when a newer version appears, the
branch is overwritten and the open pull request updated instead of opening
another one, and the pull request is closed once the Dockerfile is up to date, so
the action can run on a schedule.

The pull request looks like one from Dependabot: titled
`[Sofia] Bump Sofia from v1.13.17 to v1.13.20`, it contains

- **Release notes** of every release since the pinned version (up to 10), rendered
  like on GitHub. For tags without a GitHub release, the message of an annotated
  tag is used instead.
- **Changelog**: the entries for the new versions, if the upstream repository has a
  `CHANGELOG`, `CHANGES`, `HISTORY`, `NEWS` or `RELEASE_NOTES` file.
- **Commits**: the 10 newest commits and a link to the compare view.

Sections the upstream repository does not provide are left out.

Repositories that do not publish GitHub releases are supported too: the action then
falls back to the newest plain `vX.Y.Z` git tag (pre-release tags such as `v1.2.3-rc1`
are ignored).

## Usage

The calling job must check out the repository first and grant `contents: write` and
`pull-requests: write`.

```yaml
name: Check for new releases of the dependencies

on:
  schedule:
    - cron: "0 0 * * *"
  workflow_dispatch:

permissions: {}

jobs:
  update:
    name: Update ${{ matrix.name }}
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions:
      contents: write
      pull-requests: write
    strategy:
      fail-fast: false
      matrix:
        include:
          - name: Sofia
            repository: https://github.com/freeswitch/sofia-sip
            labels: dependencies, sofia
            branch: updater/github_actions/github/freeswitch/sofia-sip
            version-arg: SOFIA_VERSION
    steps:
      - name: Checkout
        uses: actions/checkout@v7
        with:
          persist-credentials: false

      - name: Update ${{ matrix.name }}
        uses: Quantum-Electronic-Devices/update_dependency@<commit SHA> # pin to a commit
        with:
          repository: ${{ matrix.repository }}
          name: ${{ matrix.name }}
          labels: ${{ matrix.labels }}
          branch: ${{ matrix.branch }}
          version-arg: ${{ matrix.version-arg }}
```

## Inputs

| Input         | Required | Default               | Description |
|---------------|----------|-----------------------|-------------|
| `repository`  | yes      |                       | Upstream GitHub repository URL, e.g. `https://github.com/freeswitch/sofia-sip`. |
| `name`        | yes      |                       | Human readable dependency name, used in the PR title and commit message. |
| `labels`      | yes      |                       | PR labels, comma separated. A label that cannot be added only produces a warning. |
| `branch`      | yes      |                       | The one branch the pull request is made from, e.g. `updater/sofia`. The same for every version; it is overwritten, so never push your own commits to it. |
| `version-arg` | no       | `<NAME>_VERSION`      | Dockerfile `ARG` to update. Defaults to the upper-cased name with spaces and dashes replaced by `_`, plus `_VERSION`. |
| `dockerfile`  | no       | `Dockerfile`          | Path of the Dockerfile to update. |
| `source`      | no       | `auto`                | Where to look for the upstream version: `release`, `tags` or `auto` (release, then tags). |
| `api-token`   | no       | `${{ github.token }}` | Token for GitHub API requests to the upstream repository and to render the release notes. |
| `token`       | no       | `${{ github.token }}` | Token used to push the branch and open the PR. See below. |
| `base-branch` | no       | `${{ github.ref_name }}` | Branch the PR targets. |
| `commit-user-name` | no  | `github-actions[bot]` | Login the commit is attributed to; should be the account `token` belongs to (`<app-slug>[bot]` for a GitHub App). |
| `commit-user-id`   | no  | `41898282`            | Numeric ID of that account: `gh api users/<login> --jq .id`. |

### Which token to use

Pull requests opened with the default `GITHUB_TOKEN` do **not** trigger other workflows,
so CI will not run on them. If CI must run, pass a GitHub App token (preferred) or a
fine-grained personal access token limited to the calling repository as `token`, and
set `commit-user-name` and `commit-user-id` to that account.

## Outputs

| Output                | Description |
|-----------------------|-------------|
| `updated`             | `'true'` if a newer upstream version was found. |
| `local-version`       | Version currently pinned in the Dockerfile. |
| `upstream-version`    | Latest upstream version. |
| `upstream-url`        | URL of the latest upstream release. |
| `pull-request-created` | `'true'` if this run opened a PR (`'false'` if, for example, it updated the open one). |
| `pull-request-url`    | URL of the PR this run opened, updated or closed (empty otherwise). |

## Security notes

- Upstream release notes, changelogs and commit messages are treated as untrusted. They
  are truncated to keep the PR body under GitHub's size limit, `@mentions` and bare
  `#123` references are broken up so the PR does not notify strangers or cross-link
  unrelated issues, and links to upstream issues go through `redirect.github.com`
  (as Dependabot does) so they do not show up in the upstream issues.
- Upstream tags are only accepted if they consist of `[A-Za-z0-9._+-]`, since they end up
  in `sed` expressions, branch names and PR titles.

## License

This project is licensed under the GPL v3 license - see the [LICENSE](LICENSE) file for details.
