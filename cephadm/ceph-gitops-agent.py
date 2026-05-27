#!/usr/bin/env python3
"""cephadm service spec and deploy helper for ceph-gitops-agent.

Usage:
  # Generate cephadm service spec
  python3 ceph-gitops-agent.py spec --server-url https://server:8080 --token mytoken

  # Deploy via cephadm
  python3 ceph-gitops-agent.py deploy --server-url https://server:8080 --token mytoken

  # Remove deployment
  python3 ceph-gitops-agent.py remove
"""

import argparse
import json
import subprocess
import sys
import yaml


def generate_spec(args) -> dict:
    """Generate a cephadm custom container service spec."""
    spec = {
        "service_type": "container",
        "service_id": "gitops-agent",
        "placement": {
            "label": "mon",  # Deploy on all mon nodes
        },
        "spec": {
            "image": args.image,
            "entrypoint": "/usr/local/bin/ceph-gitops-agent",
            "args": ["-c", "/etc/ceph-gitops/agent-config.yml"],
            "ports": [8081],
            "envs": [
                f"CEPH_GITOPS_TOKEN={args.token}",
            ],
            "bind_mounts": [
                # Mount host ceph config and keyring
                ["/etc/ceph:/etc/ceph:ro"],
                # Mount ceph binary
                ["/usr/bin/ceph:/usr/bin/ceph:ro"],
                # Persistent queue directory
                ["/var/lib/ceph-gitops:/var/lib/ceph-gitops:rw"],
            ],
            "volume_mounts": {},
            "dirs": ["/var/lib/ceph-gitops/event-queue"],
            "files": {
                "etc/ceph-gitops/agent-config.yml": _generate_agent_config(args),
            },
        },
    }
    return spec


def _generate_agent_config(args) -> str:
    """Generate the agent config YAML."""
    config = {
        "cluster_name": args.cluster_name,
        "cluster_fsid": "auto",
        "watcher": {
            "type": args.watcher_type,
            "ceph_user": "client.gitops-agent",
        },
        "server": {
            "url": args.server_url,
            "token": "${CEPH_GITOPS_TOKEN}",
            "retry_max": 10,
            "retry_backoff_seconds": 30,
        },
        "queue": {
            "path": "/var/lib/ceph-gitops/event-queue",
            "max_size_mb": 100,
        },
        "health": {"port": 8081},
    }

    if args.watcher_type == "log_file":
        config["watcher"]["path"] = args.log_path or "/var/log/ceph/ceph-audit.log"
    elif args.watcher_type == "journal":
        config["watcher"]["unit"] = args.journal_unit or "ceph-mon@*"

    return yaml.dump(config, default_flow_style=False)


def cmd_spec(args):
    """Print the cephadm service spec as YAML."""
    spec = generate_spec(args)
    print(yaml.dump(spec, default_flow_style=False))


def cmd_deploy(args):
    """Deploy the agent via cephadm."""
    spec = generate_spec(args)
    spec_yaml = yaml.dump(spec, default_flow_style=False)

    print("Applying cephadm service spec...")
    result = subprocess.run(
        ["ceph", "orch", "apply", "-i", "-"],
        input=spec_yaml,
        text=True,
        capture_output=True,
    )

    if result.returncode == 0:
        print("Service deployed successfully.")
        print(result.stdout)
    else:
        print(f"Deployment failed: {result.stderr}", file=sys.stderr)
        sys.exit(1)


def cmd_remove(args):
    """Remove the agent deployment."""
    print("Removing ceph-gitops-agent service...")
    result = subprocess.run(
        ["ceph", "orch", "rm", "container.gitops-agent"],
        text=True,
        capture_output=True,
    )

    if result.returncode == 0:
        print("Service removed successfully.")
    else:
        print(f"Removal failed: {result.stderr}", file=sys.stderr)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="ceph-gitops-agent cephadm helper")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Common arguments
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--server-url", required=True, help="Central server URL")
    common.add_argument("--token", required=True, help="Authentication token")
    common.add_argument("--cluster-name", default="ceph", help="Cluster name")
    common.add_argument(
        "--image",
        default="ghcr.io/org/ceph-gitops-agent:0.9.14",
        help="Container image",
    )
    common.add_argument(
        "--watcher-type",
        default="audit_channel",
        choices=["audit_channel", "log_file", "journal"],
        help="Watcher type",
    )
    common.add_argument("--log-path", default="", help="Audit log path (for log_file watcher)")
    common.add_argument("--journal-unit", default="", help="Journal unit (for journal watcher)")

    subparsers.add_parser("spec", parents=[common], help="Print cephadm service spec")
    subparsers.add_parser("deploy", parents=[common], help="Deploy via cephadm")
    subparsers.add_parser("remove", help="Remove deployment")

    args = parser.parse_args()

    if args.command == "spec":
        cmd_spec(args)
    elif args.command == "deploy":
        cmd_deploy(args)
    elif args.command == "remove":
        cmd_remove(args)


if __name__ == "__main__":
    main()
