# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM python:3.15-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017 AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/skafferi
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages ./packages
RUN uv sync --locked --no-dev --all-packages --no-editable

FROM python:3.15-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017
RUN groupadd --system --gid 10001 skafferi \
 && useradd --system --uid 10001 --gid skafferi --home-dir /data --no-create-home \
            --shell /usr/sbin/nologin skafferi \
 && install -d -o 10001 -g 10001 -m 0700 /data
COPY --from=build /opt/skafferi /opt/skafferi
COPY LICENSE NOTICE THIRD_PARTY_NOTICES.md /usr/share/doc/skafferi/
ENV PATH=/opt/skafferi/bin:$PATH SKAFFERI_HOME=/data \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
VOLUME ["/data"]
USER 10001:10001
EXPOSE 8767
HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 CMD ["skafferi", "healthcheck"]
ENTRYPOINT ["skafferi"]
CMD ["serve"]
