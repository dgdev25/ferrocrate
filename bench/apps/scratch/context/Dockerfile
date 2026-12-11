FROM alpine:3.20
COPY d /d
RUN test -L /d/bin/link && [ "$(readlink /d/bin/link)" = "../real.txt" ] && ls -laR /d
USER nobody
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD curl -fsS http://localhost:${PORT:-8080}/health || exit 1
