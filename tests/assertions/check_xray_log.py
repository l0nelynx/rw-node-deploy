"""Exercise role templates with synthetic records in disposable containers."""

import argparse
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from jinja2 import Environment, FileSystemLoader, StrictUndefined
import yaml


ROLE = Path(__file__).resolve().parents[2] / "roles/deploy-rw-by-lynx"
RUN = "/etc/s6-overlay/s6-rc.d/xray-log/run"
LOGS = "/var/log/xray"


def command(*args, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)
    if result.returncode:
        print(result.stderr, file=sys.stderr)
        result.check_returncode()
    return result.stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose-only", action="store_true")
    parser.add_argument("--compose", help="standalone Compose executable")
    parser.add_argument("--image", help="override the role's default image")
    args = parser.parse_args()
    env = Environment(loader=FileSystemLoader(ROLE / "templates"), undefined=StrictUndefined,
                      trim_blocks=True, keep_trailing_newline=True)
    env.filters.update(to_json=json.dumps, bool=bool)
    values = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
    image = args.image or values["remnanode_image"]
    values["remnanode_image"] = image
    with tempfile.TemporaryDirectory(prefix="rw-xray-test-") as tmp:
        root = Path(tmp)
        (root / ".env").touch()
        for enabled in (False, True):
            config = env.get_template("docker-compose.yml.j2").render(values, remnanode_xray_log_enabled=enabled)
            mounts = yaml.safe_load(config)["services"]["remnanode"]["volumes"]
            assert mounts[0] == "/dev/shm/:/dev/shm/"
            assert len(mounts) == (3 if enabled else 1)
            if enabled:
                assert [(m["source"], m["target"], m.get("read_only", False)) for m in mounts[1:]] == [
                    (values["remnanode_xray_log_dir"], LOGS, False), (values["remnanode_xray_log_run_path"], RUN, True)]
                assert all(m["bind"]["create_host_path"] is False for m in mounts[1:])
            (root / "compose.yml").write_text(config, encoding="utf-8")
            compose = [args.compose] if args.compose else ["docker", "compose"]
            command(*compose, "-f", str(root / "compose.yml"), "config", "-q")
        if args.compose_only:
            return

        command("docker", "pull", image)
        image_id = command("docker", "image", "inspect", "--format", "{{.Id}}", image)
        print(command("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id))
        template = env.get_template("xray-log-run.j2")
        command("docker", "run", "--rm", "--network=none", "--entrypoint=/usr/bin/timeout", image_id,
                "-k", "3", "45", "sh", "-ceu", (ROLE / "files/check-xray-log.sh").read_text(),
                "check", template.render(values))
        logs, run, archive = root / "logs", root / "run", root / "archive"
        logs.mkdir(mode=0o700)
        archive.mkdir(mode=0o700)
        run.write_text(template.render(values, remnanode_xray_log_rotate_bytes=4096), encoding="utf-8")
        run.chmod(0o755)
        expected = []
        for starts in (2, 1):
            cid = command("docker", "create", "--network=none", "--entrypoint=/bin/sh",
                          "--user", f"{os.getuid()}:{os.getgid()}",
                          "--env", "S6_KEEP_ENV=1", "--env", "PATH=/command:/usr/bin:/bin",
                          "--mount", f"type=bind,source={run},target={RUN},readonly",
                          "--mount", f"type=bind,source={logs},target={LOGS}", image_id, "-ceu",
                          'test -p /tmp/input || mkfifo /tmp/input; exec 3<>/tmp/input; exec "$1" <&3', "log", RUN)
            try:
                for i in range(starts):
                    command("docker", "restart" if i else "start", cid)
                    batch = [f"synthetic test {n:06d}" for n in range(len(expected), len(expected) + 500)]
                    expected.extend(batch)
                    command("docker", "exec", "-i", cid, "sh", "-ceu",
                            "while ! test -p /tmp/input; do sleep 0.1; done; cat > /tmp/input",
                            input="\n".join(batch) + "\n")
                    for _ in range(50):
                        command(sys.executable, str(ROLE / "files/xray-archive.py"), str(logs), str(archive), "1", "512", "10000000")
                        history = []
                        for path in sorted(archive.glob("@*.gz")):
                            with gzip.open(path, "rt") as block:
                                history.extend(block.read().splitlines())
                        try:
                            current = (logs / "current").read_text().splitlines()
                        except FileNotFoundError:  # s6 is replacing current.
                            current = []
                        if history and history + current == expected and not list(logs.glob("@*.s")):
                            break
                        time.sleep(0.1)
                    else:
                        raise AssertionError("Gzip history and current did not reproduce the synthetic input sequence")
            finally:
                command("docker", "stop", cid)
                command("docker", "rm", cid)


if __name__ == "__main__":
    main()
