# Remnanode Deployment Script

A lightweight and efficient deployment script for setting up **Remnanode**, **Nginx**, and **Steal Oneself** protection.

## Overview

This project automates the full stack deployment for a Remnawave node:
*   **Remnanode**: Automated installation, API registration, and container management.
*   **Nginx**: High-performance configuration with Proxy Protocol, SSL, and custom routing.
*   **Steal Oneself**: Automatic generation of a unique decoy (fake) website to enhance server stealth.

## Acknowledgments

This project utilizes the excellent work from the [node-templates](https://github.com/Mrvibecodic/node-templates) repository. We express our sincere gratitude and respect to **[Mrvibecodic](https://github.com/Mrvibecodic)** for providing the high-quality templates and tools used for generating the decoy sites.

## Requirements

*   **Ansible** 2.15+ and the collections in `requirements.yml`.
*   Supported targets: Debian 12/13, Ubuntu 22.04/24.04, and RHEL/Rocky/Alma 9.
*   Docker is installed and managed by the role from Docker's official repository.
*   **Cloudflare** API Token and Zone ID for automated DNS and SSL management.

## Usage

1. Configure your inventory and variables in `hosts` or `group_vars`.
2. Install external Ansible roles:
   ```bash
    ansible-galaxy install -r requirements.yml -p roles/
    ansible-galaxy collection install -r requirements.yml
   ```
3. Run the deployment:
   ```bash
   ansible-playbook -i inventory.ini deploy.yml
   ```

## Tags reference

The deployment is fully tagged, so you can run any subset with `--tags` (or exclude
parts with `--skip-tags`) instead of the whole playbook.

| Tag | Task file | What it does |
|-----|-----------|--------------|
| `warp` | *(play “Install WARP”)* | WireGuard/wgcf install, WARP+ key-pool application, handshake watchdog, and pool persistence. Affects only hosts with `install_warp=true`. |
| `docker` | `install_docker.yml` | Install Docker Engine + Compose v2; add the user to the `docker` group. |
| `repo` | `sync_repo.yml` | Install git/unzip, create the `/opt/nginx` tree, write the nginx `docker-compose.yml`, clone templates, and generate the unique decoy site. |
| `config` | `derive_config.yml`, `build_nginx_conf.yml` | Build nginx **configuration only**: public IP, subdomain list, `default.conf`, `nginx.conf` (no container restart). |
| `nginx` | `collect_pp_flags.yml`, `build_nginx_conf.yml`, `run_nginx.yml` | Everything under `config` **plus** (re)start the nginx container. |
| `sysctl` | `set_sysctl.yml` | Loads and persists `tcp_bbr`, then applies BBR, buffer sizes, `tcp_fastopen`, and optional IPv6 disable. |
| `dns` | `setup_cloudflare.yml` | Create Cloudflare A-records for the reality domain and all subdomains. |
| `certs` | `make_certs.yml` | Generate the self-signed wildcard TLS certificate. |
| `security`, `firewall` | `block_asn.yml` | nftables firewall: ASN blacklists, optional whitelist, IP-restricted panel port, Docker/monitoring rules, and persistence across reboots. Both tags select the same tasks. |
| `remnanode` | `install_remnanode.yml` | Install the remnanode container and register the node with the panel via API. |

> The bootstrap play (installs the SSH service key) is **untagged** and is therefore
> skipped whenever you filter with `--tags`. Fact gathering always runs.

### Examples

```bash
# Full deploy (all tags)
ansible-playbook -i hosts deploy.yml

# Only Remnanode (autoupdate)
ansible-playbook -i hosts deploy.yml --tags remnanode

# Only the firewall
ansible-playbook -i hosts deploy.yml --tags firewall

# Only WARP (hosts with install_warp=true)
ansible-playbook -i hosts deploy.yml --tags warp

# Rebuild nginx config AND restart the container
ansible-playbook -i hosts deploy.yml --tags nginx

# Rebuild nginx config WITHOUT restarting
ansible-playbook -i hosts deploy.yml --tags config

# Everything except cert regeneration
ansible-playbook -i hosts deploy.yml --skip-tags certs

# Preview what a tag would run (no changes)
ansible-playbook -i hosts deploy.yml --tags firewall --list-tasks
```

> `dns`, `config`, and `nginx` calculate their own derived values and can be run
> independently on an already bootstrapped host. The full deploy uses `serial: 1`
> and stops after the first critical failure.

### Firewall: restricting the panel control port

The node's control port (previously hardcoded to `2222`) is opened **only** for trusted
source IPs, via two inventory variables:

```ini
[all:vars]
panel_control_port=2222              # optional, defaults to 2222
panel_control_ip=1.2.3.4             # trusted IP, or a list: [1.2.3.4, 5.6.7.8]
```

If `panel_control_ip` is not set, the port stays closed (secure default). Port `22`
remains open for regular SSH.

## Local configuration files (gitignored)

These files live in the project root, are **not** committed, and are optional.

### `whitelist.nft` — firewall allow-list

If present, its `whitelist_v4` set is loaded before the ASN blacklists and accepted
first in the `prerouting` chain (whitelisted IPs bypass all blacklist drops). If the
file is absent, the firewall play runs normally with no whitelist. Copy
`whitelist_example.nft` to `whitelist.nft` and replace its documentation-only
addresses with private deployment values. Only the example is committed;
`whitelist.nft` remains gitignored because it may contain exact machine IPs.
Format:

```
table inet filter {
    set whitelist_v4 {
        type ipv4_addr
        flags interval
        elements = { 101.101.101.0/17, 1.2.3.0/24 }
    }
}
```

### `warp_plus.json` — shared WARP+ key pool

A fallback pool of WARP+ license keys. For any host that isn't already WARP+
`unlimited` and has no working per-host `warp_plus` var, keys are tried in order
until Cloudflare accepts one. Only `key` is required — `used_on` is back-filled
after a confirmed successful activation. A failed update does not automatically
invalidate a key, because network and rate-limit failures are indistinguishable
from a bad key; set `still_valid: false` manually when appropriate.

```json
{
  "keys": [
    { "key": "XXXX-YYYY-ZZZZ", "used_on": [], "still_valid": true }
  ]
}
```

Per-host `warp_plus` (set in the inventory) is always tried first; the pool is the fallback.

## WARP watchdog

When `install_warp=true`, a systemd timer (`warp-watchdog.timer`) restarts the `warp`
interface whenever its WireGuard handshake goes stale. The check interval is controlled
by the `warp_watchdog` inventory variable (minutes, default `10`):

```ini
[all:vars]
warp_watchdog=5
```

WARP installation is supported only on Debian/Ubuntu. Setting `install_warp=true`
on an EL host fails before any WARP changes are made.

Before running `warp_native`, the WARP play installs `python3-pexpect`, which is
required by `ansible.builtin.expect` for wgcf registration, and checks that the
target Ansible interpreter can import it. If `ansible_python_interpreter` selects
a custom Python or virtual environment, install `pexpect` there or select the
distribution Python that provides the system package. A missing import stops the
play before registration with an interpreter-specific diagnostic.

## Security and lifecycle

The bootstrap and deployment plays use the existing service key
`~/.ssh/id_ed25519` and retain the previous SSH host-key handling.

Tokens and passwords may remain in the ignored local inventory by design, but they
are never printed by role tasks. Keep `hosts` and `warp_plus.json` private, rotate
any token that was previously committed or exposed, and use file permissions that
prevent other local users from reading them.

`nginx_image`, `remnanode_image`, `templates_repo_version`, and
`docker_pull_policy` default to `latest/main` behaviour. Each run may therefore
adopt upstream changes. Set them to an explicit tag or digest when reproducibility
is required.

The public deployment knobs are `panel_control_port`, `panel_control_ip`,
`force_reinstall`, `install_warp`, `warp_watchdog`, `warp_watchdog_enabled`,
`pp_map`, `sub_count`, the Cloudflare and Remnawave credentials,
`nginx_image`, `remnanode_image`, `docker_pull_policy`,
`templates_repo_version`, `fake_site_force_regenerate`,
`firewall_public_tcp_ports`, `firewall_public_udp_ports`,
`firewall_blacklist_urls`, `firewall_whitelist_path`,
`firewall_icmp_echo_rate`, `firewall_icmp_echo_burst`,
`firewall_bad_tcp_log_rate`, `firewall_bad_tcp_log_burst`,
`firewall_lock_timeout`, `firewall_rollback_timeout`, `cf_api_base_url`, and
`public_ip_lookup_url`. `force_reinstall`
rotates the managed Remnanode secret, recreates its container, and PATCHes the
existing panel record; it never creates a duplicate record.

The firewall owns the complete target-host ruleset. Each `firewall` run validates a
candidate first, then deliberately executes `flush ruleset`, recreates the managed
`inet filter` table, and restarts Docker so its nftables/NAT chains are rebuilt. A
controller-local `whitelist.nft` can define `whitelist_v4` and optionally
`whitelist_v6` sets in `table inet filter`; it is compiled into that managed table.
The whitelist bypasses ASN drops only: malformed TCP packets are rejected before
whitelist evaluation. Essential ICMP/ICMPv6 control traffic remains available,
while echo requests are rate-limited per source.

Firewall candidates are built in isolated staging directories and serialized with
`flock`. Before activation, the role arms a transient systemd rollback timer. It
restores the previous live rules, persisted configuration, nftables enablement, and
Docker networking unless a newly opened SSH connection succeeds within
`firewall_rollback_timeout` (120 seconds by default).
Before the required Docker restart, a running Remnanode is stopped and only its
`/dev/shm/tcp_*.socket` endpoints are removed; unrelated shared-memory sockets
are preserved and the previously running container is brought back up.

## Xray log rotation in Remnanode

The `remnanode` tag persists Xray's stdout and stderr in `/var/log/remnanode` on
the host. The official image's `s6-log` writes to `current` and rotates the log
at about 64 MiB. On the host, `remnanode-xray-archive.timer` schedules the next
archive job one minute after the previous job finishes. The job compresses
completed blocks into `/var/log/remnanode-archive` and removes the oldest
gzip files when the archive exceeds 512 files or 4 GiB. Completed blocks
awaiting compression have a separate queue limited to 1 GiB and 32 blocks.

### Prepare a canary node

Open the canary node's **Config Profile** in Remnawave Panel. If several nodes
share the profile, duplicate it and set `rw_config_uuid` for the canary to the
copy's UUID. Update the following fields in the existing `log` block. Preserve
the other fields, including `maskAddress`. The role reads the profile's inbounds
and assigns the profile to the node. Edit the profile itself in Panel.

```json
{"log": {"access": "", "error": "", "loglevel": "warning", "dnsLog": false}}
```

Before changing the profile, check the existing access and error log paths,
preserve records needed for open incidents, and make sure existing logrotate
rules exclude the new log directory. On the first migration from a stock
installation, the role stops the container and takes a final copy of its
`/var/log` in a private `/opt/remnanode/log-migration-*` directory. List the
absolute paths of any additional log files in `remnanode_xray_log_legacy_paths`.
Check ownership and retention of the migration copy separately. The role skips
the copy on subsequent runs when the log directory is already mounted.

Set these variables in YAML `host_vars` or `group_vars`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `remnanode_xray_log_enabled` | `true` | Enable persistent logging and the managed logger script |
| `remnanode_xray_log_dir` | `/var/log/remnanode` | Dedicated log directory, owned by root:root with mode 0700 |
| `remnanode_xray_log_archive_dir` | `<remnanode_xray_log_dir>-archive` | Separate host directory for gzip archives, owned by root:root with mode 0700 |
| `remnanode_xray_log_queue_bytes` / `remnanode_xray_log_queue_files` | `1073741824` / `32` | Byte and file limits for completed blocks awaiting compression |
| `remnanode_xray_log_run_path` | `/opt/remnanode/xray-log-run` | Logger executable mounted read-only in the container |
| `remnanode_xray_log_rotate_bytes` | `67108864` | Size threshold for rotating the active file |
| `remnanode_xray_log_max_archives` | `512` | Maximum number of gzip archives |
| `remnanode_xray_log_max_archive_bytes` | `4294967296` | Combined size limit for gzip archives, in bytes |
| `remnanode_xray_log_gzip_level` / `remnanode_xray_log_nice` | `1` / `19` | Gzip compression level and process niceness |
| `remnanode_xray_log_reserve_bytes` | `1073741824` | Free space reserved in addition to the queue, gzip archives, and working files |
| `remnanode_xray_log_target_days` | `7` | Target retention under normal load |

Check the project dependencies, pin a tag or digest in `remnanode_image`, and
replace `CANARY` with one node from your inventory. To test idempotence, use
the same image digest for both runs and set `force_reinstall: false`.

```bash
ansible-playbook -i inventory_example.ini deploy.yml --syntax-check
python tests/assertions/check_xray_log.py
ansible-playbook -i hosts deploy.yml --tags remnanode --limit CANARY
```

The role tests the current and target images by local image ID in disposable
containers with networking disabled. It feeds the logger synthetic records,
checks their sequence across rotations, and verifies that the queue drops the
oldest blocks at each limit. Conflicting mounts, an incompatible logger, or
insufficient disk space stop deployment before the running container is
replaced. After validating Compose and starting the service, the role checks
the control port, Xray, and the arguments of the running `s6-log` process.
Ansible reports the image ID and registry digest. If startup fails, the role
restores the previous configuration files and recovers the service using its
previous local image.

### Verify logging and read archived records

Record the time on the node, make a legitimate client connection, and find its
access record with the expected test account identifier. Compare the record's
timestamp with UTC. Run the existing safe Torrent Blocker test and verify both
the webhook and the enforcement action on the test account. Access to these
records is restricted to authorized administrators on the host.

```bash
cd /opt/remnanode && docker compose config -q
docker exec remnanode date
docker exec remnanode xlogs
sudo tail -F /var/log/remnanode/current
systemctl list-timers remnanode-xray-archive.timer
sudo journalctl -u remnanode-xray-archive.service -n 20
sudo du -sh /var/log/remnanode /var/log/remnanode-archive
df -h /var/log/remnanode /var/log/remnanode-archive
sudo find /var/log/remnanode-archive -maxdepth 1 -name '@*.gz' \
  -exec zgrep -HiE 'bittorrent|TORRENT_TRACKERS|TORRENT_DHT' {} +
sudo find /var/log/remnanode -maxdepth 1 -type f \
  \( -name 'current' -o -name '@*.s' -o -name '@*.u' \) \
  -exec zgrep -HiE 'bittorrent|TORRENT_TRACKERS|TORRENT_DHT' {} +
```

To read records chronologically, sort the blocks from both directories by
their TAI64N names, then read `current`. The archiver handles completed `.s`
blocks and `.u` blocks left after an unclean shutdown. It verifies the
decompressed contents and saves the gzip archive before removing the source.
It copies existing gzip blocks without recompressing them. If archiving fails,
check the service journal and retry with `sudo systemctl start remnanode-xray-archive.service`.

After a normal container restart and again after changing a rotation setting,
confirm that earlier records are readable and new records arrive. To check
idempotence, compare `docker inspect -f '{{.Id}}' remnanode` before and after
a second run of the same playbook. The container ID should match.

To size the archive for seven days, measure the size and number of completed
archives over several intervals, including peak traffic. Account for rotations
of `current` during each interval. Compare compressed sizes with the byte count
after `gzip -dc`. For an initial byte budget, multiply compressed bytes per day
by the target number of days and a safety factor of 1.25. Check the file count
limit against the observed rotation rate, including `.u` blocks.

Size the queue for peak traffic over the timer interval and the time needed to
process a batch. Allow room for archiver downtime. If the queue fills, s6 can
remove the oldest blocks before the host compresses them. Monitor service
errors and queue growth. After a week, check the timestamp of the oldest
available record to confirm actual retention. Quiet nodes may retain logs longer.

Monitor free space, CPU, I/O wait, `/proc/pressure/io`, and client latency during
rotation. In blocking mode (`-b`), a write failure can delay Xray. The active
file (`current`), queue, temporary gzip file, and migration copy use space in addition to the
archive budget. The logs provide connection history. Correlating an outbound
NAT source port with a specific account requires additional data.

### Roll back one node

Set `remnanode_xray_log_enabled: false` in the node's `host_vars`, or pass the
flag for a single run as shown below. If needed, specify a previously verified
image digest. Compose recreates the service with the stock logger, and the role
stops the archive timer. The gzip history, queued blocks, and migration copies
remain on the host.

```bash
ansible-playbook -i hosts deploy.yml --tags remnanode --limit CANARY \
  -e '{"remnanode_xray_log_enabled":false}'
```

## Tests

The repository uses isolated Molecule scenarios. They never contact production
Cloudflare or Remnawave APIs and use sentinel credentials plus a local mock API.
All target containers are disposable and the firewall scenario is privileged
because it deliberately executes `flush ruleset` inside its own network namespace.

Install the test toolchain and project dependencies:

```bash
python -m pip install -r tests/requirements-test.txt
ansible-galaxy role install --force -r requirements.yml -p roles
ansible-galaxy collection install -r requirements.yml
```

Run one scenario:

```bash
molecule test -s api
MOLECULE_DISTRO=debian12 MOLECULE_IMAGE=debian:12 molecule test -s system
```

Available scenarios are `system`, `api`, `firewall`, `tags`, `warp`, and `ssh`.
`system` tests the complete stable converge except firewall; firewall has a separate
scenario because a deliberate complete ruleset replacement is always reported as a
change. Automatic CI runs use Ubuntu 24.04. Other supported distributions can still
be tested locally by overriding `MOLECULE_DISTRO` and `MOLECULE_IMAGE`.

`cf_api_base_url` and `public_ip_lookup_url` exist to make external HTTP dependencies
replaceable in tests. Their production defaults remain the official Cloudflare API
and `api.ipify.org`.

## License

BSD / MIT
