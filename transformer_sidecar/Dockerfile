FROM python:3.11

WORKDIR /servicex
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 && apt-get clean

RUN python3 -m pip install --upgrade pip

ENV  POETRY_VERSION=2.1.1
RUN pip install poetry==$POETRY_VERSION

COPY pyproject.toml pyproject.toml
COPY poetry.lock poetry.lock

RUN poetry config virtualenvs.create false && \
    poetry install --no-root --no-interaction --no-ansi


RUN useradd -ms /bin/bash output -G sudo && passwd -d output
RUN chgrp -R 0 /home/output && chmod -R g+rwX /home/output
RUN useradd -g 0 -ms /bin/bash celery

USER celery

# Turn this on so that stdout isn't buffered - otherwise logs in kubectl don't
# show up until much later!
ENV PYTHONUNBUFFERED=1

COPY scripts/ ./scripts/
# Copy over the source
COPY src/ ./

ADD gai.conf /etc/gai.conf

ENV X509_USER_PROXY=/tmp/grid-security/x509up
ENV X509_CERT_DIR=/etc/grid-security/certificates
ENV PYTHONPATH=/servicex
