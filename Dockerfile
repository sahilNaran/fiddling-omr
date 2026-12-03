# Fiddling sheet-reading service. AGPL-3.0, because it runs homr (see README.md).
#
# Build: docker build -t fiddling-omr omr-service
# Run:   docker run --rm -p 8080:8080 fiddling-omr
#
# The same image runs on AWS Lambda: each function sets its own entry point
# (python -m awslambdaric) and command (app.handlers.api or app.handlers.worker), and
# HOME=/tmp, since only /tmp is writable there. See aws/reader.yaml.
#
# Nothing here is tied to one CPU architecture: every dependency ships wheels for
# both arm64 and amd64. Lambda runs it on arm64.

FROM python:3.12-slim-bookworm

# onnxruntime 1.32 sends Microsoft usage telemetry unless this is set.
ENV ORT_DISABLE_TELEMETRY=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Download homr's models and the OCR models used for title detection now, so the
# image carries every weight and a cold start never touches the network.
RUN homr --init

# Prove it: load every model with the network switched off.
RUN --network=none python -c "from homr import main as m, title_detection as t; \
m.download_weights(False, False, False); t.download_ocr_weights(); print('all weights present')"

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin omr

COPY LICENSE README.md ./
COPY app ./app

USER omr

ENV OMR_WORK_DIR=/tmp/omr \
    PORT=8080

EXPOSE 8080

CMD ["python", "-m", "app"]
