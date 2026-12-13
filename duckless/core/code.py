"""What `--code` ships: the files of a local directory, as PYTHONPATH would see them."""

from pathlib import PurePath

from duckless.core.errors import InvalidJobError

# Tooling and caches, never imported by the job.
SKIPPED_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".idea",
        ".vscode",
        "node_modules",
    }
)
SKIPPED_SUFFIXES = frozenset({".pyc", ".pyo"})
# Secrets kept next to the code: never shipped to the work bucket.
SKIPPED_NAMES = frozenset({".DS_Store", ".env", ".envrc"})
MAX_CODE_BYTES = 50 * 1024**2


def is_shipped(relative: PurePath) -> bool:
    """For a file of the directory, by its path relative to it."""
    return (
        not any(part in SKIPPED_DIRS for part in relative.parts[:-1])
        and relative.suffix not in SKIPPED_SUFFIXES
        and relative.name not in SKIPPED_NAMES
        and not relative.name.startswith(".env.")
    )


def check_code_size(total_bytes: int, directory: str) -> None:
    """Code, not data: a large directory is a data folder or a virtualenv passed by mistake."""
    if total_bytes > MAX_CODE_BYTES:
        raise InvalidJobError(
            f"--code {directory}: {total_bytes / 1024**2:.0f} MB to ship, more than {MAX_CODE_BYTES // 1024**2} MB; "
            "point it at the package directory, and put data on GCS"
        )
