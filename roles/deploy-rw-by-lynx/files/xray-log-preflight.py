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


def check_sources(logs, run, archive):
    for path in (logs, run, archive):
        require(path.is_absolute() and path.resolve() == path and path != Path("/"),
                f"Use a dedicated absolute path without symlinks: {path}")
    require(logs != run and logs not in run.parents and run not in logs.parents,
            "Use separate paths for the logger and its history")
    for path in (logs, run, PROJECT / "xray-archive.py"):
        require(archive != path and archive not in path.parents and path not in archive.parents,
                "Use a separate, dedicated host archive directory")
    helper = PROJECT / "xray-archive.py"
    require(run != helper and logs != helper and logs not in helper.parents and helper not in logs.parents,
            "Logger paths conflict with the host archiver")
    if archive.exists():
        require(archive.is_dir(), f"Expected an archive directory: {archive}")
        for entry in archive.iterdir():
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                continue
            require(stat.S_ISREG(mode) and (entry.name == ".xray-archive.tmp" or
                    (entry.suffix == ".gz" and ARCHIVE.fullmatch(entry.stem))),
                    f"Unexpected contents in {archive}. Choose a dedicated archive directory.")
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
                        for path in [logs, logs / "current", logs / ("@" + "0" * 24 + ".s"),
                                     archive, archive / ("@" + "0" * 24 + ".s.gz")]:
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


def check_space(logs, archive, queue_budget, budget, rotate, reserve, backup):
    # A queue, archive, backup, Docker and OS can share a device or live apart.
    by_device = {}

    def account(path, growth):
        mount = next(p for p in (path, *path.parents) if p.exists())
        device = mount.stat().st_dev
        by_device[device] = (mount, by_device.get(device, (None, reserve))[1] + growth)

    for directory, cap, work, suffix in ((logs, queue_budget, 2 * rotate, ""), (archive, budget, 2 * rotate, ".gz")):
        mount = next(p for p in (directory, *directory.parents) if p.exists())
        fs_type = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", mount], text=True).strip()
        require(fs_type not in ("tmpfs", "ramfs"), f"{directory} needs a persistent filesystem")
        used = 0
        for path in directory.glob("@*" + suffix):
            if not ARCHIVE.fullmatch(path.stem if suffix else path.name):
                continue
            try:
                used += path.stat().st_size
            except FileNotFoundError:
                continue
        account(directory, max(0, cap - used) + work)
    account(PROJECT, backup)
    account(Path("/"), 0)
    account(Path(docker("info", "--format", "{{.DockerRootDir}}").strip()), 0)
    for path, required in by_device.values():
        free = shutil.disk_usage(path).free
        require(free >= required, f"{path}: need {required} free bytes, have {free}")


def main():
    logs, run, container, budget, rotate, reserve, extra, archive, queue_budget = sys.argv[1:]
    logs, run, archive = Path(logs), Path(run), Path(archive)
    check_sources(logs, run, archive)
    check_project_mounts(logs, run)
    paths = migration_paths(container, logs, run, json.loads(extra))
    check_space(logs, archive, int(queue_budget), int(budget), int(rotate), int(reserve), backup_size(container, paths))
    print(json.dumps(paths))


if __name__ == "__main__":
    main()
