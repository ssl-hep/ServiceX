FROM sslhep/rucio-client:main

USER root

# Create app directory
WORKDIR /usr/src/app

# for CA certificates

RUN mkdir -p /etc/grid-security/certificates /etc/grid-security/vomsdir

RUN yum -y update

ENV POETRY_VERSION=2.1.1
RUN python3 -m pip install --upgrade pip

RUN pip install poetry==$POETRY_VERSION
COPY pyproject.toml pyproject.toml
COPY poetry.lock poetry.lock

# Install into our own virtualenv, not the system site-packages. The base image already has
# newer copies of some of our locked dependencies there, and poetry writes over them without
# uninstalling, leaving packages with files from two versions.
RUN poetry config virtualenvs.in-project true && \
    poetry install --no-root --no-interaction --no-ansi

# The chart runs `python3 x509_updater.py`, so make python3 the virtualenv's
ENV PATH="/usr/src/app/.venv/bin:$PATH"

COPY . .

# build
RUN echo "Timestamp:" `date --utc` | tee /image-build-info.txt

ENV X509_USER_PROXY=/tmp/x509up

CMD ["sh", "-c", "python3", "x509_updater.py", "--voms", "$VOMS"]
