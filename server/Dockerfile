FROM python:3.11-slim

WORKDIR /app

# Install git (required for GitPython) and tini (PID 1 reaper for git gc grandchildren)
RUN apt-get update && apt-get install -y --no-install-recommends \
        git openssh-client tini && \
    rm -rf /var/lib/apt/lists/*

# Install server package
COPY server/ /app/server/
RUN pip install --no-cache-dir /app/server/

# Create non-root user (fixed UID for predictable volume ownership)
RUN useradd -r -u 1001 -m -d /home/appuser -s /sbin/nologin appuser

# Create directories and set ownership
# /app/server is chowned so that `pip install ./server/[test]` works as appuser in CI
RUN mkdir -p /data/ceph-gitops-repo /etc/ceph-gitops /secrets && \
    chown -R appuser:appuser /data/ceph-gitops-repo /secrets /home/appuser /app

EXPOSE 8080

USER appuser

# Mark the repo dir as safe so git works even if the volume was created by root
# (handles the transition from root → appuser without requiring manual chown first)
RUN git config --global --add safe.directory /data/ceph-gitops-repo

ENTRYPOINT ["/usr/bin/tini", "-s", "--", "ceph-gitops-server"]
CMD ["-c", "/etc/ceph-gitops/server-config.yml"]
