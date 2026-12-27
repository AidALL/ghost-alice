"""Validate an installed schema-1 Aside login without executing its contents."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import plistlib
import stat

import macos_launcher
from installer import adapter_inventory, aside_login
from installer.adapter_model import BASE, MANIFEST, READER
from installer_assets import path_entry_kind


@dataclass(frozen=True)
class PreviousReader:
    home: Path
    profile: str
    platform: str
    python: str
    argv: tuple[str, ...]
    manifest_digest: str

    def verify(self) -> None:
        """Recheck the installed registration, including after a stop or a rollback."""
        raw = adapter_inventory.read_external_local(self.home / MANIFEST, self.home / ".ghost-alice")
        if raw is None or self != read_registration(self.home, self.profile, self.platform, raw):
            raise ValueError(f"Aside registration changed for profile {self.profile}")


def read_registration(home: Path, profile: str, platform: str, raw: bytes) -> PreviousReader:
    manifest = adapter_inventory.load_manifest(raw, home, platform=platform)
    if (manifest["schema"] != 1 or manifest["login_roots"] or profile not in manifest["login"]
            or "python_executable" in manifest or "aside" in manifest.get("python_executables", {})):
        raise ValueError("Expected an original Aside login registration")
    files = manifest["files"]

    def owned(path: Path) -> bytes:
        data = adapter_inventory.read_local(path, home)
        if data is None or hashlib.sha256(data).hexdigest() != files.get(path.relative_to(home).as_posix()):
            raise ValueError(f"Missing or edited Aside registration file: {path}")
        return data

    token = manifest["login"][profile]
    script = home / READER
    owned(script)
    lifetime = home / BASE / f"aside-{profile}.enabled"
    # The coordinator removes this marker during a stop. Never recreate a different authorization.
    if (files.get(lifetime.relative_to(home).as_posix()) != hashlib.sha256(token.encode()).hexdigest()
            or adapter_inventory.read_local(lifetime, home) not in (None, token.encode())
            or path_entry_kind(lifetime.with_suffix(".ready")) != "absent"):
        raise ValueError(f"Conflicting Aside lifetime for profile {profile}")
    _, directory = aside_login.resolve_login_root(home, platform=platform)
    login = directory / aside_login.expected_filename(profile, platform=platform)
    if not login.is_relative_to(home):
        raise ValueError("A schema-1 login must be inside its owner's home")
    entry = owned(login)
    if platform == "darwin":
        try:
            first = plistlib.loads(entry)["ProgramArguments"][0]
        except (plistlib.InvalidFileException, KeyError, TypeError, IndexError) as exc:
            raise ValueError("Invalid Aside LaunchAgent") from exc
        launcher = aside_login.launcher(script, profile)
        if launcher.relative_to(home).as_posix() in files:
            body = owned(launcher)
            python = macos_launcher.parse_launcher_interpreter(body)
            if (first != str(launcher) or not python or body != macos_launcher.python_launcher(python)
                    or stat.S_IMODE(launcher.stat().st_mode) != 0o700):
                raise ValueError("Invalid Aside launcher")
        else:
            python = first
    else:
        # The original serializers always quoted the first path. Require the entire entry to
        # round-trip below, including the exact prefix and line endings.
        python = entry.decode("utf-8").partition('"')[2].partition('"')[0]
        first = python
    if (not isinstance(python, str) or not python.isprintable() or not Path(python).is_absolute()
            or ".." in Path(python).parts or not Path(python).is_file()):
        raise ValueError("Invalid Aside interpreter")
    argv = [Path(first), "-I", "-B", script, "--profile", profile, "--watch-profile",
            "--lifetime-file", lifetime, "--lifetime-id", token]
    if entry != aside_login.render_entry(profile, argv, platform=platform):
        raise ValueError("Unexpected Aside login arguments")
    return PreviousReader(home, profile, platform, python, tuple(map(str, argv)), hashlib.sha256(raw).hexdigest())
