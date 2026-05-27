FROM python:3.11-slim

WORKDIR /app

# Install tini (PID 1 reaper to prevent zombie subprocesses from ceph CLI calls)
RUN apt-get update && apt-get install -y --no-install-recommends tini && \
    rm -rf /var/lib/apt/lists/*

# Install agent package
COPY agent/ /app/agent/
RUN pip install --no-cache-dir /app/agent/

# Create non-root user (mirrors server Dockerfile).
# The agent runs as non-root by default — ceph access is via a dedicated
# read-only keyring (client.gitops-agent) mounted from the host, not via
# nsenter or --privileged.  Legacy nsenter deployments can override with
# --user root in the container run command.
RUN groupadd -r appuser && useradd -r -g appuser -d /home/appuser -m appuser

# Create directories for queue and config, owned by appuser.
# Also chown /app so CI can run `pip install '/app/agent/[test]'` as appuser
# (setuptools needs to write egg-info inside the source directory).
RUN mkdir -p /var/lib/ceph-gitops/event-queue /etc/ceph-gitops && \
    chown -R appuser:appuser /var/lib/ceph-gitops /app

USER appuser

EXPOSE 8081

ENTRYPOINT ["/usr/bin/tini", "-s", "--", "ceph-gitops-agent"]
CMD ["-c", "/etc/ceph-gitops/agent-config.yml"]
