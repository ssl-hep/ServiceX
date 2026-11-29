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
  # The Temporal orchestrator connects as its own restricted role. Its grants are
  # re-applied after every upgrade, so they always match the current schema.
  if [ -n "$ORCHESTRATOR_DB_PASSWORD" ]; then
    FLASK_APP=servicex_app/app.py flask orchestrator-db-role || exit 1;
  fi
fi
[ -d "/default_users" ] && python3 servicex/cli/create_default_users.py

exec gunicorn -b [::]:5000 $RELOAD --workers=5 --threads=1 --timeout 120 --log-level=warning --access-logfile /tmp/gunicorn.log --error-logfile - "servicex_app:create_app()"
# to log requests to stdout  --access-logfile -
