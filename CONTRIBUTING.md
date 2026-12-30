# Contributing

Contributions are welcome: bug reports, fixes, new venues and adapters, checks for AlphaVerify, and corrections to the documentation. This page explains how to set up the project and what a pull request needs.

## Setup

You need Python 3.11, 3.12, 3.13, or 3.14, CMake 3.16 or newer, a C++17 compiler, and pip 25.1 or newer (for dependency groups).

```bash
git clone https://github.com/Salmon46/GammaTrade-Public-Release.git gammatrade
cd gammatrade
python -m venv .venv
source .venv/bin/activate        # .venv\Scripts\activate on Windows
pip install -e . --group dev
```

The `dev` group installs every optional extra and the test and lint tools. Run the last command again after changing anything in `cpp/`, since that is what rebuilds the C++ core.

## Checks

```bash
pytest -n auto              # no network access needed; takes up to a few minutes
ruff check . && ruff format .
mypy
```

For changes in `cpp/`, also build and run the C++ tests:

```bash
cmake -S cpp -B build && cmake --build build --config Release
ctest --test-dir build -C Release --output-on-failure
```

For changes in the Docker services, run the integration tests with Docker running. They build the images first, unless `GAMMATRADE_NO_BUILD` is set:

```bash
pytest tests/integration
```

After changing `proto/gammatrade.proto`, regenerate the Python messages with `scripts/compile_proto.sh`, which needs `grpcio-tools`.

The documentation is in `docs/`. To preview it locally:

```bash
pip install -e . --group docs
mkdocs serve
```

The site is built with `mkdocs build --strict` on every push to `main`, so a broken link fails the build.

## Pull requests

- For anything large, open an issue first, so that no work is wasted on a change that doesn't fit.
- Add a test that fails without your change. Tests must not use the network.
- If users will notice the change, add a line to `CHANGELOG.md` under an `Unreleased` heading at the top.
- For a new venue, read [Extending GammaTrade](https://salmon46.github.io/GammaTrade-Public-Release/extending/#venues), and say in the pull request what you tested against the real service.
- Keep the Python and C++ versions of anything that exists in both, such as an indicator, in agreement, and extend the parity tests when you change one.

## Reporting bugs

The most useful reports include the command or a short strategy that shows the problem, the symbols and dates, and the output of `gammatrade info`. Remove API keys before posting anything. Security problems go through the [private advisory form](https://github.com/Salmon46/GammaTrade-Public-Release/security/advisories/new) instead.

## Code of conduct

Everyone taking part is expected to follow the [code of conduct](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/CODE_OF_CONDUCT.md).
