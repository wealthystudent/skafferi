# SPDX-License-Identifier: Apache-2.0

"""File-based secret storage and scoped read-only access (Spec 01 §3.5)."""

import hmac
import os
import re
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Final

from skafferi.config.home import Home

SECRET_NAME_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class SecretError(ValueError):
    """Raised when a secret name is invalid or a secret file fails safety checks."""


def validate_secret_name(name: str) -> str:
    if not SECRET_NAME_RE.fullmatch(name):
        raise SecretError(f"Invalid secret name: {name!r}")
    return name


class Secret:
    """Opaque secret wrapper that never exposes its value in repr() or str()."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('***')"

    def __str__(self) -> str:
        return "Secret('***')"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        return hmac.compare_digest(self._value, other._value)

    __hash__ = None  # type: ignore[assignment]


def _validate_stat(
    st: os.stat_result,
    *,
    path: Path,
    name: str,
    allow_root_readonly: bool = False,
) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise SecretError(f"Secret {name!r} at {path} must not be a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise SecretError(f"Secret {name!r} at {path} must be a regular file")
    euid = os.geteuid()
    mode = stat.S_IMODE(st.st_mode)
    if allow_root_readonly and st.st_uid == 0 and st.st_uid != euid:
        # systemd LoadCredential mounts read-only root-owned files (0400/0440 + ACL).
        if (mode & 0o027) != 0:
            raise SecretError(
                f"Secret {name!r} at {path} has unsafe mode {oct(mode)}; "
                "systemd credentials must not be world-accessible or group-writable"
            )
        return
    if st.st_uid != euid:
        raise SecretError(
            f"Secret {name!r} at {path} is owned by uid {st.st_uid}, expected uid {euid}"
        )
    if (mode & 0o077) != 0:
        raise SecretError(
            f"Secret {name!r} at {path} has unsafe mode {oct(mode)}; run chmod 0600 {path}"
        )


def _read_secret_file(
    path: Path,
    *,
    name: str,
    allow_root_readonly: bool = False,
) -> Secret:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SecretError(f"Cannot read secret {name!r} at {path}: {exc}") from exc

    _validate_stat(st, path=path, name=name, allow_root_readonly=allow_root_readonly)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SecretError(f"Cannot open secret {name!r} at {path}: {exc}") from exc

    try:
        f_st = os.fstat(fd)
        _validate_stat(f_st, path=path, name=name, allow_root_readonly=allow_root_readonly)
    except SecretError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise SecretError(f"Cannot stat secret {name!r} at {path}: {exc}") from exc

    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except OSError as exc:
        raise SecretError(f"Cannot read secret {name!r} at {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SecretError(f"Secret {name!r} at {path} is not valid UTF-8") from exc

    return Secret(raw.rstrip("\r\n"))


class SecretStore:
    """Resolve secrets: *_FILE env > CREDENTIALS_DIRECTORY > $SKAFFERI_HOME/secrets."""

    def __init__(
        self,
        home: Home,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._home = home
        self._env: dict[str, str] = dict(os.environ if env is None else env)

    def resolve_source(self, name: str) -> tuple[str, Path] | None:
        """Return (source_kind, path) for the highest-precedence secret source, or None."""
        validate_secret_name(name)

        env_key = f"SKAFFERI_SECRET_{name.upper()}_FILE"
        env_path_raw = self._env.get(env_key, "").strip()
        if env_path_raw:
            return ("env_file", Path(env_path_raw))

        cred_dir_raw = self._env.get("CREDENTIALS_DIRECTORY", "").strip()
        if cred_dir_raw:
            cred_path = Path(cred_dir_raw) / name
            if cred_path.exists() or cred_path.is_symlink():
                return ("credentials_directory", cred_path)

        home_path = self._home.secrets_dir / name
        if home_path.exists() or home_path.is_symlink():
            return ("home_secrets", home_path)

        return None

    def get(self, name: str) -> Secret | None:
        """Load a secret by name, or return None if absent from all configured sources."""
        resolved = self.resolve_source(name)
        if resolved is None:
            return None
        source_kind, path = resolved
        return _read_secret_file(
            path,
            name=name,
            allow_root_readonly=(source_kind == "credentials_directory"),
        )

    def require(self, name: str) -> Secret:
        """Load a secret by name, raising SecretError if absent."""
        secret = self.get(name)
        if secret is None:
            raise SecretError(f"Required secret {name!r} is not configured")
        return secret

    def scoped(self, allowed_names: Iterable[str]) -> "ScopedSecretAccessor":
        return ScopedSecretAccessor(self, frozenset(allowed_names))


class ScopedSecretAccessor:
    """Read-only secret accessor restricted to an explicit allowlist of secret names."""

    def __init__(self, store: SecretStore, allowed_names: frozenset[str]) -> None:
        for name in allowed_names:
            validate_secret_name(name)
        self._store = store
        self._allowed_names = allowed_names

    @property
    def allowed_names(self) -> frozenset[str]:
        return self._allowed_names

    def get(self, name: str) -> str | None:
        if name not in self._allowed_names:
            raise KeyError(f"Secret {name!r} is outside allowed scope")
        secret = self._store.get(name)
        return None if secret is None else secret.reveal()
