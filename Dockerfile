# The limacharlie CLI, as published on PyPI. Built by cloudbuild_docker.yaml.
#
#   docker build --build-arg VERSION=5.25.0 -t limacharlie:5.25.0 - < Dockerfile
FROM python:3.13-slim

ARG VERSION
RUN test -n "$VERSION" \
    && pip install --no-cache-dir --root-user-action=ignore "limacharlie==$VERSION" \
    && test "$(python -c 'import limacharlie; print(limacharlie.__version__)')" = "$VERSION"

ENTRYPOINT [ "limacharlie" ]
