#!/bin/sh

# Initialize reload flag
RELOAD=""

# Parse command line arguments
for arg in "$@"
do
    if [ "$arg" = "--reload" ]; then
        RELOAD="--reload"
        break
    fi
done

mkdir instance

# SQLite doesn't handle migrations, so rely on SQLAlchmy table creation
if grep "sqlite://" $APP_CONFIG_FILE; then
  echo "SQLLite DB, so skipping db migrations";
else
  FLASK_APP=servicex_app/app.py flask db upgrade;
fi
[ -d "/default_users" ] && python3 servicex/cli/create_default_users.py

while true; do
  celery --config servicex_app.celery.celeryconfig \
         --broker="$RABBIT_MQ_URL" -A servicex_app.celery.server_tasks worker \
         --loglevel=info \
         --concurrency=5 ;
done &

# prometheus_client multiprocess mode is for the gunicorn workers only: the
# migration step above also calls create_app(), and would otherwise leave
# metric files behind that no gunicorn child_exit hook ever cleans up.
PROM_DIR="${PROMETHEUS_MULTIPROC_DIR:-/tmp/prometheus_multiproc}"
rm -rf "$PROM_DIR"
mkdir -p "$PROM_DIR"

exec env PROMETHEUS_MULTIPROC_DIR="$PROM_DIR" gunicorn -c gunicorn.conf.py -b [::]:5000 $RELOAD --workers=5 --threads=1 --timeout 120 --log-level=warning --access-logfile /tmp/gunicorn.log --error-logfile - "servicex_app:create_app()"
# to log requests to stdout  --access-logfile -
