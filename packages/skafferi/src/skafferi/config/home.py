# SPDX-License-Identifier: Apache-2.0

"""$SKAFFERI_HOME layout, path resolution, permission checks, and DECOMMISSIONED sentinel."""

import os
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from skafferi.config.precedence import ConfigError

_DECOMMISSION_KEYS: Final[frozenset[str]] = frozenset(
    {"decommissioned_at", "instance_id", "moved_to_hint"}
)


@dataclass(frozen=True, slots=True)
class Home:
    root: Path
    config_toml: Path
    household_toml: Path
    db_path: Path
    secrets_dir: Path
    prompts_dir: Path
    run_dir: Path
    import_dir: Path
    backups_dir: Path
    decommissioned_file: Path

    @classmethod
    def from_root(cls, root: Path) -> "Home":
        resolved = root.expanduser().resolve()
        return cls(
            root=resolved,
            config_toml=resolved / "config.toml",
            household_toml=resolved / "household.toml",
            db_path=resolved / "skafferi.db",
            secrets_dir=resolved / "secrets",
            prompts_dir=resolved / "prompts",
            run_dir=resolved / "run",
            import_dir=resolved / "import",
            backups_dir=resolved / "backups",
            decommissioned_file=resolved / "DECOMMISSIONED",
        )


@dataclass(frozen=True, slots=True)
class DecommissionMarker:
    decommissioned_at: str
    instance_id: str
    moved_to_hint: str


def resolve_home(
    cli_home: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Home:
    """Resolve $SKAFFERI_HOME via --home > SKAFFERI_HOME > XDG_STATE_HOME/skafferi."""
    environ = os.environ if env is None else env
    if cli_home is not None:
        return Home.from_root(cli_home)

    env_home = environ.get("SKAFFERI_HOME", "").strip()
    if env_home:
        return Home.from_root(Path(env_home))

    xdg_state = environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Home.from_root(Path(xdg_state) / "skafferi")

    user_home_raw = environ.get("HOME", "").strip()
    base_home = Path(user_home_raw) if user_home_raw else Path.home()
    return Home.from_root(base_home / ".local" / "state" / "skafferi")


def init_home(home: Home) -> None:
    """Create the $SKAFFERI_HOME directory tree with mode 0700."""
    dirs = (
        home.root,
        home.secrets_dir,
        home.prompts_dir,
        home.run_dir,
        home.import_dir,
        home.backups_dir,
    )
    for directory in dirs:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)


def _check_strict_path(
    path: Path,
    *,
    euid: int,
    recommended_mode: str,
    forbid_symlink: bool = False,
) -> list[str]:
    violations: list[str] = []
    try:
        st = path.lstat()
    except FileNotFoundError:
        return violations

    if forbid_symlink and stat.S_ISLNK(st.st_mode):
        violations.append(f"{path} must be a regular file, not a symlink")
        return violations

    if st.st_uid != euid:
        violations.append(
            f"{path} is owned by uid {st.st_uid}, expected uid {euid}; "
            f"fix ownership and run chmod {recommended_mode} {path}"
        )

    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o077) != 0:
        violations.append(
            f"{path} has unsafe permissions {oct(mode)}; run chmod {recommended_mode} {path}"
        )
    return violations


def _is_readonly_mount(path: Path) -> bool:
    try:
        vfs = os.statvfs(path)
    except OSError:
        return False
    return bool(vfs.f_flag & os.ST_RDONLY)


def _check_config_toml_permissions(path: Path, *, euid: int) -> list[str]:
    violations: list[str] = []
    try:
        st = path.lstat()
    except FileNotFoundError:
        return violations

    if stat.S_ISLNK(st.st_mode):
        st = path.stat()

    mode = stat.S_IMODE(st.st_mode)
    if _is_readonly_mount(path):
        if (mode & 0o002) != 0:
            violations.append(f"{path} is world-writable ({oct(mode)}); run chmod 0600 {path}")
        return violations

    if st.st_uid != euid:
        violations.append(
            f"{path} is owned by uid {st.st_uid}, expected uid {euid}; "
            f"fix ownership and run chmod 0600 {path}"
        )

    # Permits 0600, 0400, 0640, 0440 (no world bits, no group write/exec bits).
    if (mode & 0o037) != 0:
        violations.append(
            f"{path} has unsafe permissions {oct(mode)} (expected 0600 or 0640); "
            f"run chmod 0600 {path}"
        )
    return violations


def check_home_permissions(home: Home) -> list[str]:
    """Verify ownership and permissions across $SKAFFERI_HOME; returns actionable violations."""
    euid = os.geteuid()
    violations: list[str] = []

    violations.extend(_check_strict_path(home.root, euid=euid, recommended_mode="0700"))
    violations.extend(_check_strict_path(home.secrets_dir, euid=euid, recommended_mode="0700"))
    violations.extend(_check_strict_path(home.run_dir, euid=euid, recommended_mode="0700"))

    for db_file in (
        home.db_path,
        Path(f"{home.db_path}-wal"),
        Path(f"{home.db_path}-shm"),
    ):
        violations.extend(_check_strict_path(db_file, euid=euid, recommended_mode="0600"))

    if home.secrets_dir.exists() and home.secrets_dir.is_dir():
        for entry in sorted(home.secrets_dir.iterdir()):
            violations.extend(
                _check_strict_path(
                    entry,
                    euid=euid,
                    recommended_mode="0600",
                    forbid_symlink=True,
                )
            )

    violations.extend(_check_config_toml_permissions(home.config_toml, euid=euid))
    return violations


def is_file_decommissioned(home: Home) -> bool:
    """Return True if the $SKAFFERI_HOME/DECOMMISSIONED file sentinel is present."""
    return home.decommissioned_file.exists() or home.decommissioned_file.is_symlink()


def read_decommission_file(home: Home) -> DecommissionMarker | None:
    """Parse $SKAFFERI_HOME/DECOMMISSIONED TOML if present, else return None."""
    path = home.decommissioned_file
    if not path.exists() and not path.is_symlink():
        return None
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {path}: {exc}") from exc

    unknown = sorted(set(raw) - _DECOMMISSION_KEYS)
    if unknown:
        raise ConfigError(f"Unknown key(s) in {path}: {', '.join(unknown)}")

    decommissioned_at = raw.get("decommissioned_at")
    instance_id = raw.get("instance_id")
    moved_to_hint = raw.get("moved_to_hint", "")
    if not isinstance(decommissioned_at, str) or not decommissioned_at.strip():
        raise ConfigError(f"Invalid or missing decommissioned_at in {path}")
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ConfigError(f"Invalid or missing instance_id in {path}")
    if not isinstance(moved_to_hint, str):
        raise ConfigError(f"Invalid moved_to_hint in {path}")

    return DecommissionMarker(
        decommissioned_at=decommissioned_at,
        instance_id=instance_id,
        moved_to_hint=moved_to_hint,
    )


def resolve_cards_dirs(home: Home, *, env: Mapping[str, str] | None = None) -> tuple[Path, Path]:
    """Where recipe pages are written, and the same folder as the assistant's host sees it.

    SKAFFERI_CARDS_DIR defaults to $SKAFFERI_HOME/cards; SKAFFERI_CARDS_HOST_DIR defaults to it.
    """
    environ = os.environ if env is None else env
    out = Path(environ.get("SKAFFERI_CARDS_DIR", "").strip() or (home.root / "cards"))
    host = Path(environ.get("SKAFFERI_CARDS_HOST_DIR", "").strip() or out)
    return out, host
