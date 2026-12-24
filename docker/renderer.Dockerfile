# Renderer image: Playwright's Chromium headless shell plus the one-job driver.
# Build only through scripts/build_renderer.py (context: renderer/), which pins the
# browser digest from config/renderer.lock.json and verifies the result.
ARG BASE_IMAGE=python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
FROM ${BASE_IMAGE}
ARG EXPECTED_BROWSER_SHA256=
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY requirements.lock /opt/renderer/requirements.lock
RUN python -m pip install --require-hashes -r /opt/renderer/requirements.lock \
 && playwright install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/* /root/.cache /tmp/* \
 && useradd --create-home --uid 10001 renderer \
 && dpkg-query -W -f='${Package}=${Version}\n' | sort > /opt/renderer/packages.txt
COPY driver.py /opt/renderer/driver.py
# Fails the build when the downloaded browser differs from the locked digest.
RUN python -I /opt/renderer/driver.py build-info "$EXPECTED_BROWSER_SHA256" \
    > /opt/renderer/build-info.json
USER 10001:10001
WORKDIR /tmp
# One render per container; the KILL wrapper bounds idle polling plus one render.
ENTRYPOINT ["timeout", "--signal=KILL", "300", "python", "-I", "/opt/renderer/driver.py"]
CMD ["serve"]
