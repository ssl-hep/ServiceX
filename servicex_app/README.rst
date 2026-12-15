ServiceX REST Server
====================

.. image:: https://travis-ci.org/ssl-hep/ServiceX_transformer.svg?branch=pytest
    :target: https://travis-ci.org/ssl-hep/ServiceX_App
.. image:: https://codecov.io/gh/ssl-hep/ServiceX_App/branch/develop/graph/badge.svg
  :target: https://codecov.io/gh/ssl-hep/ServiceX_App
.. image:: https://img.shields.io/badge/License-BSD%203--Clause-blue.svg
   :target: https://opensource.org/licenses/BSD-3-Clause

This is a flask app for receiving user requests and orchestrating the ServiceX
services:

.. image:: doc/sequence_diagram.png

Listing recent transforms
-------------------------

Use ``GET /servicex/transformation?limit=30&summary=true`` to fetch the 30 most
recent transforms. The response keeps the ``{"requests": [...]}`` format.

* ``limit`` accepts 1 to 1000 rows. Pages use descending submission time,
  then descending database ID for ties. Without a limit the existing
  unpaginated listing remains available.
* ``offset`` skips rows after filtering by ``submitted_by`` and sorting.
  It requires a limit and defaults to zero. Add ``&offset=30`` for the next
  page. New submissions can shift rows between page requests.
* ``summary=true`` omits ``selection`` and ``failure-info``. Fetch the full
  record with ``GET /servicex/transformation/<request_id>`` when needed.

User Management
---------------
If ``ENABLE_AUTH`` is set to True, an identity management system will be
enabled. Users will need to create accounts in order to make requests.
The system consists of two components: authentication (verification of each
user's identity) and authorization (control of access to API resources).

Authentication
**************
Authentication is currently implemented via an interface to an OpenID Connect
provider of your choice. It has so far been tested with `Globus <https://www.globus.org/>` and Keycloak.
Prospective users must visit the ServiceX website included in this Flask app
at its hosted domain. There, they can sign in via the OIDC provider.
A corresponding ServiceX user account will be created.
Existing users can also visit the website to view information associated with
their account.

By default there is an additional step where new users need to be approved. If successful
authentication with the OIDC provider can be considered to constitute authorization to use
ServiceX as well, then this step can be skipped.

Authorization for Requests
*************
If authentication is enabled, API resources will be protected with JWT bearer
tokens. Authenticated users will be issued a ServiceX API token, which is a JWT
refresh token containing their identity. This refresh token can be used to
obtain access tokens, which are required in order to access protected resources.

Clients accessing the ServiceX API, such as the
`Python client <https://github.com/ssl-hep/ServiceX_frontend>`_,
should accept the API token as a configuration value or environment variable,
and use it to obtain access tokens and make requests. Requests to secured
endpoints should have an HTTP header called ``Authorization`` with a value
of ``Bearer <access_token>``.

Administrators
**************
Admin accounts are used to manage other users. The API server supports a
``JWT_ADMIN`` config property, which should be set to the email address of the
initial admin user. The first user to sign up with this email address will be
made an admin user automatically. This should be done immediately after
deployment.

Unless the system is set up to auto-accept new users, new users are marked as pending,
and will be unable to submit requests until
approved. ServiceX admins can view the pending users with a GET on the
``/pending`` endpoint. They can approve a pending user with a POST to
``/accept`` with a body of:

.. code:: json

    {
        "email": "<the email>"
    }

The API can also be configured to send notifications of new user registrations
to a Slack channel of choice, allowing administrators to approve pending users
directly from Slack. This requires setting up a Slack app and supplying the
``SLACK_SIGNING_SECRET`` and ``SIGNUP_WEBHOOK_URL`` config values. For full
details, see the `ServiceX README <https://github.com/ssl-hep/ServiceX>`_.

Email notifications can be sent to users when they are approved via Mailgun.
All this requires is setting the ``MAILGUN_API_KEY`` and ``MAILGUN_DOMAIN``
config values.

Local Development
-----------------
First install the app and test dependencies with:

.. code:: bash

    pip install -e ".[test]"


The application depends on the psycopg2 library to access postgres. The
install for this library can be tricky on some desktop environments. You may have better luck with
the pre-built binary package. Edit ``setup.py`` and replace ``psycopg2``
with ``psycopg2-binary`` and try to pip install again.

Running Tests
*************
We use flake8 to verify coding standards. You can run this tool over your code
with the command

.. code:: bash

    flake8

We use pytest to verify the code. These tests can be run with the command

.. code:: bash

    python -m pytest


Detailed Transformer Logging
----------------------------
It can be complicated to debug issues inside the transformers on a very large
dataset. To make it easier, detailed log statements are sent back from the
transformers and stored in the postgres database. If you need to interrogate
this database you can forward the postgres port to your development system with

.. code:: bash

	kubectl port-forward xaod-postgresql-0 5432:5432

Then use your favorite postgres sql client to connect to this
database with the connection URL``jdbc:postgresql://localhost:5432/postgres``
with the user postgres and the password leftfoot1.

Database Migration
------------------
We use the alembic tooling under ``Flask-Migrate`` library to manage migration of
database as schema evolves.

Alembic stores database versions in the ``migrations`` directory. These are
applied to the database as part of ``boot.sh``

Create a new version of the database after updating ``models.py`` with the
command:

.. code:: bash

	FLASK_APP=servicex/app.py APP_CONFIG_FILE=../app.conf flask db migrate -m "<<release version>>"

This will add a new script under ``migrations`` directory. Check it for
accuracy and check it into the repo to have it applied when the built docker
image is next run against a database.



Building Docker Image
---------------------

.. code:: bash

   docker build -t servicex_app .


Running Docker
--------------

.. code:: bash

   docker run --name servicex-app --rm -p8000:5000 \
    --mount type=bind,source="$(pwd)"/sqlite,target=/sqlite \
    -e APP_CONFIG_FILE=/home/servicex/docker-dev.conf \
    servicex_app:latest

Cleaning up old Transformation Queues
-------------------------------------

It's easy to accumulate a bunch of transformation queues during testing.
It would be quite tedious to try to delete them via the management
console. You can install the rabbitmqadmin cli and then with some tricky
scripting batch delete queues:

.. code:: bash

   ./d.sh $(python  rabbitmqadmin -V / --port=30182 -u user -p leftfoot1 list queues | grep ".*-.*" | awk '{print $2}')
