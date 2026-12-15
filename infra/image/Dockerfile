ARG BASE_IMAGE
FROM ${BASE_IMAGE}
COPY requirements.txt /tmp/parser-requirements.txt
RUN uv pip install --system --no-cache -r /tmp/parser-requirements.txt
