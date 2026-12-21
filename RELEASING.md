# Releasing labfsm

Releases are published by GitHub Actions (`.github/workflows/release.yml`) when a version
tag is pushed. The workflow runs the whole CI, checks the tag against the version, builds
and smoke-tests the package, publishes it to [PyPI](https://pypi.org/project/labfsm/) and
creates the GitHub release with the version's changelog section. Nothing is uploaded from a
laptop, and no PyPI token is stored anywhere: PyPI trusts the workflow itself
([Trusted Publishing](https://docs.pypi.org/trusted-publishers/)).

## One-time setup

1. **PyPI account.** Create one at <https://pypi.org/account/register/> and turn on
   two-factor authentication (PyPI requires it to publish).
2. **A pending publisher for `labfsm`.** The project does not exist on PyPI yet, so register
   it as *pending*: <https://pypi.org/manage/account/publishing/>, section "Add a new pending
   publisher", tab GitHub:

    | field | value |
    |---|---|
    | PyPI Project Name | `labfsm` |
    | Owner | `dnicotra` |
    | Repository name | `labfsm` |
    | Workflow name | `release.yml` |
    | Environment name | `pypi` |

   The first successful publish creates the project and turns the pending publisher into a
   normal one. Until then the name is not reserved: publish soon after registering it.
3. **A `pypi` environment on GitHub.** Repository *Settings → Environments → New
   environment*, name `pypi`. Under *Deployment protection rules*, add yourself as a
   **required reviewer**: every publish then waits for you to press *Approve* in the
   Actions run, after the tests have passed. Under *Deployment branches and tags*, allow
   only tags matching `v*`.
4. *(Optional)* Protect the release tags: *Settings → Rules → Rulesets → New tag ruleset*,
   target `v*`, restrict creation and deletion to yourself.

## Making a release

Version numbers follow [Semantic Versioning](https://semver.org/): `MAJOR.MINOR.PATCH`.

1. **Prepare it in a pull request:**
    - set `__version__` in `src/labfsm/__init__.py` (the only place the version is
      written; `pyproject.toml` reads it);
    - in `CHANGELOG.md`, turn `## Unreleased` into `## X.Y.Z — YYYY-MM-DD` with the release
      date, and put a new empty `## Unreleased` above it.

   Merge it once CI is green.

2. **Tag the merge commit on `main` and push the tag:**

    ```console
    $ git checkout main && git pull
    $ git tag -a v1.0.0 -m "labfsm 1.0.0"
    $ git push origin v1.0.0
    ```

3. **Follow the run** in *Actions → Release*. It runs the full CI first (about 5 minutes),
   then builds. If you set up a required reviewer, approve the `pypi` deployment when it
   asks. Then it publishes and creates the GitHub release.

4. **Check the result:**

    ```console
    $ python -m venv /tmp/check && /tmp/check/bin/pip install "labfsm[nats,ui]==1.0.0"
    $ /tmp/check/bin/labfsm --version
    labfsm 1.0.0
    ```

   and look at <https://pypi.org/project/labfsm/> (the README is its description) and the
   release on GitHub.

## When something goes wrong

- **The run fails before the `pypi` job** (tests, tag check, build): nothing was published.
  Fix it in a pull request, then move the tag to the new commit:

    ```console
    $ git push --delete origin v1.0.0 && git tag -d v1.0.0
    $ git checkout main && git pull
    $ git tag -a v1.0.0 -m "labfsm 1.0.0" && git push origin v1.0.0
    ```

- **The `pypi` job fails**: usually the Trusted Publishing setup does not match (the
  workflow name, the environment name, or the repository owner on PyPI). Fix the setting
  on PyPI or GitHub and re-run the failed jobs; the tag can stay.
- **After a publish**, a version can never be uploaded again, even if it is deleted. Fix the
  problem and release the next patch version (`1.0.1`). A broken release can be *yanked* on
  PyPI (*Manage project → Releases → Options → Yank*): pip then skips it unless it is asked
  for by its exact version.
