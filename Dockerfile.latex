ARG PYTHON_IMAGE=python:3.11.14-slim@sha256:c8271b1f627d0068857dce5b53e14a9558603b527e46f1f901722f935b786a39
FROM ${PYTHON_IMAGE}
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
RUN apt-get update \
    && apt-get install -y --no-install-recommends texlive-latex-extra texlive-fonts-extra texlive-fonts-recommended texlive-xetex texlive-lang-cyrillic fonts-dejavu-core lmodern poppler-utils \
    && mkdir /compiler \
    && dpkg-query -W > /compiler/package-versions.txt \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home compiler
RUN apt-get update \
    && apt-get install -y --no-install-recommends cm-super \
    && dpkg-query -W > /compiler/package-versions.txt \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/compile_resume.py /compiler/compile_resume.py
USER compiler
WORKDIR /input
ENTRYPOINT ["python", "/compiler/compile_resume.py"]
