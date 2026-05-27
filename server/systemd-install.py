#!/usr/bin/env python3
"""Standalone installer for ceph-gitops-server systemd service (Podman/Docker).

No external dependencies — stdlib only. Designed to be extracted from the
container image and run on the target host:

    podman run --rm ceph-gitops-server:latest cat /app/server/systemd-install.py > /tmp/si.py
    sudo python3 /tmp/si.py install --ssh-key /path/to/deploy-key

Subcommands:
    show     Print the generated unit file to stdout (no root required).
    install  Write unit + env file, daemon-reload, enable and start.
    remove   Stop, disable, remove unit file, daemon-reload.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

SERVICE_NAME = "ceph-gitops-server"
UNIT_PATH = Path(f"/etc/systemd/system/{SERVICE_NAME}.service")
CONFIG_DIR = Path("/etc/ceph-gitops")

UNIT_TEMPLATE = textwrap.dedent("""\
    [Unit]
    Description=ceph-gitops server ({runtime_name})
    After={runtime_service}
    Requires={runtime_service}

    [Service]
    Type=exec
    Restart=on-failure
    RestartSec=10
    TimeoutStartSec=120

    ExecStartPre=-{runtime} rm -f {name}
    ExecStartPre=-{runtime} volume create {data_volume}

    ExecStart={runtime} run --rm --name {name} \\
      --network host \\
      --env-file {env_file} \\
      -v {data_volume}:/data/ceph-gitops-repo \\
      -v {config}:/etc/ceph-gitops/server-config.yml:ro \\
      -v {ssh_key}:/root/.ssh/ceph-gitops:ro \\
      {image} \\
      -c /etc/ceph-gitops/server-config.yml

    ExecStop={runtime} stop -t 30 {name}

    [Install]
    WantedBy=multi-user.target
""")

ENV_TEMPLATE = textwrap.dedent("""\
    # ceph-gitops server secrets — uncomment and set as needed
    #CEPH_GITOPS_TOKEN=
    #GITHUB_TOKEN=
""")


def find_runtime(override: str | None = None) -> tuple[str, str]:
    """Return (binary_path, runtime_name). Tries podman first, then docker."""
    if override:
        path = shutil.which(override)
        if path is None:
            print(f"error: {override} not found in PATH", file=sys.stderr)
            sys.exit(1)
        return path, override
    for name in ("podman", "docker"):
        path = shutil.which(name)
        if path is not None:
            return path, name
    print("error: neither podman nor docker found in PATH", file=sys.stderr)
    sys.exit(1)


def resolve_path(p: str) -> str:
    return str(Path(p).expanduser().resolve())


def render_unit(args: argparse.Namespace) -> str:
    runtime_path, runtime_name = find_runtime(args.runtime)
    runtime_service = f"{runtime_name}.service"
    return UNIT_TEMPLATE.format(
        runtime=runtime_path,
        runtime_name=runtime_name,
        runtime_service=runtime_service,
        name=SERVICE_NAME,
        image=args.image,
        config=resolve_path(args.config),
        ssh_key=resolve_path(args.ssh_key),
        data_volume=args.data_volume,
        env_file=resolve_path(args.env_file),
    )


def add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--runtime", choices=["podman", "docker"], default=None,
                        help="Container runtime (default: auto-detect, prefers podman)")
    parser.add_argument("--image", default="ceph-gitops-server:latest",
                        help="Container image (default: ceph-gitops-server:latest)")
    parser.add_argument("--config", default="/etc/ceph-gitops/server-config.yml",
                        help="Host path to server config YAML")
    parser.add_argument("--ssh-key", required=True,
                        help="Host path to git deploy key")
    parser.add_argument("--data-volume", default="ceph-gitops-repo",
                        help="Named volume for git repo (default: ceph-gitops-repo)")
    parser.add_argument("--env-file", default="/etc/ceph-gitops/server.env",
                        help="Env file for secrets (default: /etc/ceph-gitops/server.env)")


def cmd_show(args: argparse.Namespace) -> None:
    print(render_unit(args), end="")


def cmd_install(args: argparse.Namespace) -> None:
    if os.geteuid() != 0:
        print("error: install must be run as root (try sudo)", file=sys.stderr)
        sys.exit(1)

    if UNIT_PATH.exists() and not args.force:
        print(f"error: {UNIT_PATH} already exists (use --force to overwrite)",
              file=sys.stderr)
        sys.exit(1)

    unit_content = render_unit(args)

    # Create config directory
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    # Write unit file
    UNIT_PATH.write_text(unit_content)
    print(f"wrote {UNIT_PATH}")

    # Write env template if it doesn't exist (preserve user secrets on reinstall)
    env_path = Path(resolve_path(args.env_file))
    env_path.parent.mkdir(parents=True, exist_ok=True)
    if not env_path.exists():
        env_path.write_text(ENV_TEMPLATE)
        env_path.chmod(0o600)
        print(f"wrote {env_path} (mode 0600)")
    else:
        print(f"kept existing {env_path}")

    # Reload and enable
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print("systemctl daemon-reload")

    if args.no_start:
        subprocess.run(["systemctl", "enable", SERVICE_NAME], check=True)
        print(f"enabled {SERVICE_NAME} (not started — use systemctl start {SERVICE_NAME})")
    else:
        subprocess.run(["systemctl", "enable", "--now", SERVICE_NAME], check=True)
        print(f"enabled and started {SERVICE_NAME}")


def cmd_remove(_args: argparse.Namespace) -> None:
    if os.geteuid() != 0:
        print("error: remove must be run as root (try sudo)", file=sys.stderr)
        sys.exit(1)

    subprocess.run(["systemctl", "stop", SERVICE_NAME],
                   check=False)  # may already be stopped
    subprocess.run(["systemctl", "disable", SERVICE_NAME],
                   check=False)

    if UNIT_PATH.exists():
        UNIT_PATH.unlink()
        print(f"removed {UNIT_PATH}")
    else:
        print(f"{UNIT_PATH} not found — nothing to remove")

    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print("systemctl daemon-reload")
    print()
    print("Note: config, env file, and container volumes were preserved.")
    print("Remove them manually if no longer needed:")
    print(f"  rm -rf {CONFIG_DIR}")
    print("  podman volume rm ceph-gitops-repo  # or: docker volume rm ceph-gitops-repo")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manage the ceph-gitops-server systemd service (Podman/Docker)")
    sub = parser.add_subparsers(dest="command", required=True)

    # show
    show_parser = sub.add_parser("show", help="Print generated unit file to stdout")
    add_common_args(show_parser)

    # install
    install_parser = sub.add_parser("install", help="Install and start the service")
    add_common_args(install_parser)
    install_parser.add_argument("--no-start", action="store_true",
                                help="Enable but don't start the service")
    install_parser.add_argument("--force", action="store_true",
                                help="Overwrite existing unit file")

    # remove
    sub.add_parser("remove", help="Stop and remove the service")

    args = parser.parse_args()

    if args.command == "show":
        cmd_show(args)
    elif args.command == "install":
        cmd_install(args)
    elif args.command == "remove":
        cmd_remove(args)


if __name__ == "__main__":
    main()
