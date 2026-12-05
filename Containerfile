# grouse-tools — one MCP extension for every grouse server-side feature.
FROM python:3.12-slim

# The vendored implementations are stdlib-only by rule (see vendor/README.md): no pip layer,
# no PyPI on the startup path. If that ever changes, pin exact versions here.
WORKDIR /opt/grouse-tools
COPY src/ /opt/grouse-tools/src/
COPY vendor/ /opt/grouse-tools/vendor/
COPY run_http.py /opt/grouse-tools/

ENV PYTHONPATH=/opt/grouse-tools/src:/opt/grouse-tools/vendor \
    PYTHONUNBUFFERED=1 \
    GROUSE_TOOLS_HTTP_PORT=8770

USER 65532:65532
EXPOSE 8770
ENTRYPOINT ["python3", "/opt/grouse-tools/run_http.py"]
