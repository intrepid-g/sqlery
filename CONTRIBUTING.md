# Contributing to Sqlery

Thanks for your interest in contributing to Sqlery. This guide covers everything you need to get started.

## Development Setup

**Requirements:** Python 3.13+, [uv](https://docs.astral.sh/uv/)

```bash
# Clone and install
git clone https://github.com/intrepid-g/sqlery.git
cd sqlery
uv sync --locked --extra dev
```

## Running Tests

```bash
# Run all tests
uv run --no-sync pytest

# Run with coverage
uv run --no-sync pytest --cov=sqlery

# Run a specific test file
uv run --no-sync pytest tests/test_core_standalone.py
```

CI runs its steps through `tests/ci.sh`, which works on any machine with PostgreSQL:

```bash
source .venv/bin/activate
export PG_SERVER=postgresql://postgres:postgres@localhost:5432
EXPECT_POSTGRES=15 tests/ci.sh check   # is this the right environment?
tests/ci.sh list unit postgres         # what will run, failed last time first
tests/ci.sh run unit postgres
```

## Code Style

This project uses **black** for formatting and **ruff** for linting. Both are configured with a line length of 100 characters targeting Python 3.13+.

```bash
# Format code
uv run --no-sync black src/ tests/

# Lint code
uv run --no-sync ruff check src/ tests/

# Lint and auto-fix
uv run --no-sync ruff check --fix src/ tests/
```

Please check formatting with Black and lint with Ruff before submitting a PR.

## Type Hints

Sqlery uses full type annotations. Use modern built-in types (`list`, `dict`, `tuple`, `set`, `X | None`) rather than imports from `typing`.

## Pull Request Process

1. Fork the repository and create a feature branch from `main`.
2. Make your changes with clear, focused commits.
3. Add or update tests for any new or changed behavior.
4. Ensure all tests pass and code is formatted/linted.
5. Open a pull request with a brief description of the change and its motivation.

## Commit Messages

Use conventional commit format:

```
(type): short description
```

Types: `feat`, `fix`, `docs`, `test`, `chore`, `refactor`, `perf`

## Reporting Issues

Open an issue on GitHub with:

- A clear description of the problem or suggestion.
- Steps to reproduce (for bugs).
- Your Python version, OS, and database backend (PostgreSQL or SQLite).

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
