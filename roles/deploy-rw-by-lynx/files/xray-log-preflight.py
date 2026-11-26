"""Read-only checks on the Docker host. stdout is a list of paths to migrate."""

import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


PROJECT = Path("/opt/remnanode")
LOGS = "/var/log/xray"
RUN = "/etc/s6-overlay/s6-rc.d/xray-log/run"
ARCHIVE = re.compile(r"@[0-9a-f]{24}\.[su]")


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


def check_sources(logs, run):
    for path in (logs, run):
        require(path.is_absolute() and path.resolve() == path and path != Path("/"),
                f"Use a dedicated absolute path without symlinks: {path}")
    require(logs != run and logs not in run.parents and run not in logs.parents,
            "Use separate paths for the logger and its history")
    require(run.parent.is_dir(), f"Create the logger's parent directory: {run.parent}")
    if run.exists():
        require(run.is_file() and run.stat().st_nlink == 1 and run.stat().st_size < 4096
                and b"# Managed by deploy-rw-by-lynx." in run.read_bytes().splitlines(),
                f"Refusing to overwrite an unmanaged logger: {run}")
    if logs.exists():
        require(logs.is_dir(), f"Expected a directory: {logs}")
        for entry in logs.iterdir():
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:  # rotation raced directory enumeration
                continue
            require(stat.S_ISREG(mode) and
                    (ARCHIVE.fullmatch(entry.name) or entry.name in {
                        "current", "lock", "state", "previous", "processed", "newstate"
                    }), f"Unexpected contents in {logs}. Choose a dedicated s6 directory.")
    configs = [Path("/etc/logrotate.conf"), *Path("/etc/logrotate.d").glob("*")]
    for config in configs:
        if config.is_file():
            for line in config.read_text(errors="replace").splitlines():
                for token in line.split("#", 1)[0].split():
                    pattern = token.strip('"')
                    if pattern.startswith("/"):
                        # Match path components independently (a glob cannot span '/').
                        for path in [logs, logs / "current", logs / ("@" + "0" * 24 + ".s")]:
                            parts = Path(pattern).parts
                            if len(parts) == len(path.parts):
                                require(not all(fnmatch.fnmatchcase(p, g) for p, g in zip(path.parts, parts)),
                                        f"Resolve conflicting logrotate policy in {config}")


def check_project_mounts(logs, run):
    if not (PROJECT / "docker-compose.yml").exists():
        return
    # Interpolated environment values must never be printed.
    config = json.loads(docker("compose", "--project-directory", str(PROJECT),
                               "config", "--format", "json"))
    services = config["services"]
    require(set(services) == {"remnanode"}, "Reconcile additional Compose services before migration")
    service = services["remnanode"]
    require(not service.get("tmpfs"), "Resolve configured tmpfs mounts before migration")
    allowed = {"/dev/shm": "/dev/shm", LOGS: str(logs), RUN: str(run)}
    for mount in service.get("volumes", []):
        dest = mount["target"].rstrip("/")
        require(mount["type"] == "bind" and allowed.get(dest) == mount.get("source", "").rstrip("/")
                and bool(mount.get("read_only")) == (dest == RUN),
                f"Resolve configured mount at {dest} before changing Compose")


def migration_paths(container, logs, run, extra):
    if not container:
        return []
    info = json.loads(docker("inspect", container))[0]
    labels = info["Config"].get("Labels") or {}
    require(labels.get("com.docker.compose.project.working_dir") == str(PROJECT) and
            labels.get("com.docker.compose.service") == "remnanode" and
            (PROJECT / "docker-compose.yml").is_file(),
            "Existing remnanode is not owned by the expected Compose project")
    allowed = {"/dev/shm": "/dev/shm", LOGS: str(logs), RUN: str(run)}
    mounts = {m["Destination"].rstrip("/"): m for m in info["Mounts"]}
    for dest, mount in mounts.items():
        require(mount["Type"] == "bind" and allowed.get(dest) == mount["Source"].rstrip("/")
                and mount["RW"] == (dest != RUN),
                f"Resolve unmanaged mount at {dest} before changing Compose")
    require(not info["HostConfig"].get("Tmpfs"), "Resolve existing tmpfs mounts before migration")
    if LOGS in mounts:
        return []
    paths = ["/var/log", *extra]
    for path in extra:
        require(re.fullmatch(r"/(?:[\w.-]+/)*[\w.-]+", path) and
                not {".", ".."}.intersection(Path(path).parts) and
                all(path != other and Path(other) not in Path(path).parents
                    for other in paths if other != path) and paths.count(path) == 1,
                "Use distinct absolute legacy log paths outside /var/log")
    for line in docker("diff", container).splitlines():
        action, _, path = line.partition(" ")
        if action in ("A", "C") and Path(path).name in ("access.log", "error.log"):
            require(any(path == p or Path(p) in Path(path).parents for p in paths),
                    "File logs outside /var/log detected. Set remnanode_xray_log_legacy_paths.")
    return paths


def backup_size(container, paths):
    size = 0
    for path in paths:
        # Works on stopped containers too. Tar stream size includes block padding.
        with subprocess.Popen(["docker", "cp", f"{container}:{path}", "-"], stdout=subprocess.PIPE) as proc:
            for block in iter(lambda: proc.stdout.read(1024 * 1024), b""):
                size += len(block)
            require(proc.wait() == 0, f"Cannot read legacy logs at {path}")
    return size


def check_space(logs, budget, rotate, reserve, backup):
    current_fs = next(p for p in (logs, *logs.parents) if p.exists())
    fs_type = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", current_fs], text=True).strip()
    require(fs_type not in ("tmpfs", "ramfs"), f"{logs} needs a persistent filesystem")
    archived = 0
    for path in logs.glob("@*"):
        if ARCHIVE.fullmatch(path.name):
            try:
                archived += path.stat().st_size
            except FileNotFoundError:
                continue
    required = max(0, budget - archived) + 3 * rotate + reserve
    if current_fs.stat().st_dev == PROJECT.stat().st_dev:
        required += backup
    else:
        require(shutil.disk_usage(PROJECT).free >= backup + reserve,
                f"Insufficient space on {PROJECT} for migration and system reserve")
    free = shutil.disk_usage(current_fs).free
    require(free >= required, f"{current_fs}: need {required} free bytes, have {free}")
    for path in ("/", docker("info", "--format", "{{.DockerRootDir}}").strip()):
        require(shutil.disk_usage(path).free >= reserve, f"Insufficient system reserve on {path}")


def main():
    logs, run, container, budget, rotate, reserve, extra = sys.argv[1:]
    logs, run = Path(logs), Path(run)
    check_sources(logs, run)
    check_project_mounts(logs, run)
    paths = migration_paths(container, logs, run, json.loads(extra))
    check_space(logs, int(budget), int(rotate), int(reserve), backup_size(container, paths))
    print(json.dumps(paths))


if __name__ == "__main__":
    main()
