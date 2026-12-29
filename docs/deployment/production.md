# ServiceX in production

This guide is aimed at those interested in making production ServiceX
deployments that are publicly accessible and require authentication.

For a guide to making a simple deployment of ServiceX with no extra features,
check out our [basic deployment guide](basic.md).

## Prerequisites
- A Kubernetes cluster running K8s version 1.16 or later
with an ingress controller such as NGINX.
- [Helm 3](https://helm.sh/docs/intro/install/) installed.
- You've used the ServiceX CLI to install your grid certificates on
your cluster (if not, see the basic guide).
- An initial `values.yaml` file for making working ServiceX deployments,
such as the one in the basic guide.

## External access

It's easy to deploy a ServiceX instance with no external access, but this
is of limited value. We will now update `values.yaml` to add external ingress.

### Adding an Ingress to the ServiceX app

Configure an Ingress resource for the ServiceX API server by adding the
following section to your values file:
```yaml
app:
    ingress:
        enabled: true
        class: <ingress class>
        host: <domain name for your deployment>
```

The ServiceX API server will be located at a subdomain of the domain name
given in `app.ingress.host`.
The name of the subdomain will match the Helm release name
(the first position argument provided with the `helm install` command),
so the full URL will be `<helm release name>.<app.ingress.host value>`.

For example, if your values file contains:
```yaml
app:
    ingress:
        enabled: true
        host: servicex.ssl-hep.org
```
and you deployed the helm chart with
```
helm install -f values.yaml --version v1.0.0-rc.3 my-release ssl-hep/servicex
```
then the instance's URL would be `my-release.servicex.ssl-hep.org`.

You should also make sure the host has a DNS A record pointing this
subdomain at the external IP address of your ingress controller.

The `app.ingress.class` value is used to set the `kubernetes.io/ingress.class`
annotation on the Ingress resource. It defaults to `nginx`, but you can set a
different value, such as `traefik`.

### Adding an Ingress to Minio
ServiceX stores files in a Minio object store which is deployed as a
subchart. The Helm chart for Minio has its own support for an Ingress,
which we can activate like so:

```yaml
minio:
  apiIngress:
    enabled: true
    annotations:
      kubernetes.io/ingress.class: <ingress class>
    hostname: my-release-minio.servicex.ssl-hep.org
```

Unlike the ServiceX Ingress, the subchart doesn't know the name of our
deployment, so you need to hardcode it in the Minio Ingress host
(this is a current limitation of the Minio chart).
The value should be `<helm release name>-minio.<app.ingress.host value>`.

Transformers outside the cluster upload their results through this Ingress, and
NGINX rejects request bodies over 1 MiB by default, with
`413 Request Entity Too Large`. The ServiceX chart therefore sets
`nginx.ingress.kubernetes.io/proxy-body-size: "0"` (no limit) on it, and merges
this with the annotations you add. To set a limit of your own, override that
annotation, but keep it well above 5 MiB, the smallest part size that the
transformers upload large files in.

The annotation only works with the community
[ingress-nginx](https://kubernetes.github.io/ingress-nginx/) controller. With the
F5 NGINX controller, set `nginx.org/client-max-body-size: "0"` instead. If you use
an external object store, or have another proxy in front of the Ingress, raise the
limit there too.

### Ingress at CERN k8s cluster
For ingress to work at CERN, one needs at least two loadbalancers allowed for your project.
CERN documentation is
[here](https://clouddocs.web.cern.ch/networking/load_balancing.html#kubernetes-service-type-loadbalancer).

Start by turning off the charts ingress:
```yaml
app:
  ingress:
    enabled: false
```

Create loadbalancer service like this:
```yaml
apiVersion: v1
kind: ServiceX
metadata:
  name: ServiceX-LB
  namespace: <your-namespace>
  labels:
    app: <appname>-servicex-app
spec:
  ports:
    - port: 80
      targetPort: 8000
      protocol: TCP
  selector:
    app: <appname>-servicex-app
  type: LoadBalancer
```

 Verify that you can access it using just IP, then create a DNS for it:
```
openstack loadbalancer set --description my-domain-name ServiceX-LB
ping my-domain-name.cern.ch
```

Once service is accessible from inside CERN, you may ask for the firewall to be open, process is described [here.](https://clouddocs.web.cern.ch/containers/tutorials/firewall.html#servicetype-loadbalancer)
The procedure should be repeated for MinIO.

## Configuring Ingress resources to use TLS
It's a good idea to enable TLS for both of these Ingress resources.
There are two ways to do this: you can either obtain certificates and
install the TLS Secrets manually, or you can use the
[cert-manager](https://cert-manager.io/docs/) Kubernetes add-on to
issue certificates and create the Secrets automatically.
Separate guides for both options are provided below.

Either way, the first step is to set `app.ingress.tls.enabled` to `true`.

### Without cert-manager
First, obtain a TLS certificate and private key for each Ingress
(two pairs in total).
This can be done using a trusted Certificate Authority (CA), such as
[Let's Encrypt](https://letsencrypt.org/).
Make sure that each certificate Common Name matches the hostname of the
corresponding Ingress.

Once you have your certs, you can install them to your cluster as [TLS Secrets](https://kubernetes.io/docs/concepts/configuration/secret/#tls-secrets):

`kubectl create secret tls <secret_name> --cert=<cert path> --key=<key path>`

By default, the ServiceX chart looks for a Secret named
`<helm release name>-app-tls`. You can specify a different name in your values
using `app.ingress.tls.secretName`.

Your final values should look something like:
```yaml
app:
  ingress:
    enabled: true
    host: servicex.ssl-hep.org
    tls:
      enabled: true
      secretName: my-release-app-tls
```

Adding TLS to the Minio subchart is slightly different.
The configuration is as follows:
```yaml
minio:
  apiIngress:
    enabled: true
    annotations:
      kubernetes.io/ingress.class: <ingress class>
    hostname: my-release-minio.servicex.ssl-hep.org
    tls: true
    extraTls:
      - hosts:
        - my-release-minio.servicex.ssl-hep.org
        secretName: my-release-minio-tls
```
Remember to replace `my-release` and `servicex.ssl-hep.org` with your Helm release name and app ingress host, respectively.
Here, you must specify a secret name; there is no default.

### With cert-manager
Alternately, you can let cert-manager handle the TLS certificates.
To use it, complete the following steps:

- [Install cert-manager](https://cert-manager.io/docs/installation/kubernetes/)
on your cluster if it's not already installed.
- Deploy one or more ClusterIssuers, or check that one is already present.
The Let's Encrypt staging and production ClusterIssuers are recommended.
- In `values.yaml`, set `app.ingress.tls.clusterIssuer` to the name of the
ClusterIssuer you'd like to use (e.g. `letsencrypt-prod`).
Browsers will trust `letsencrypt-prod` automatically, but bear in mind that
it's subject to [rate limits](https://letsencrypt.org/docs/rate-limits/),
so it's best to use `letsencrypt-staging` for development.

Your values should now look like:
```yaml
app:
  ingress:
    tls:
      enabled: true
      clusterIssuer: letsencrypt-prod
```

For more information, see the cert-manager [guide to securing nginx-ingress](https://cert-manager.io/docs/tutorials/acme/ingress).

To enable TLS for Minio, use the following configuration:
```yaml
minio:
  apiIngress:
    enabled: true
    annotations:
      kubernetes.io/ingress.class: <ingress class>
      cert-manager.io/cluster-issuer: letsencrypt-prod
      acme.cert-manager.io/http01-edit-in-place: "true"
    hostname: my-release-minio.servicex.ssl-hep.org
    tls: true
    extraTls:
       - hosts:
         - my-release-minio.servicex.ssl-hep.org
         secretName: my-release-minio-tls
```
Once again, remember to replace `my-release` and `servicex.ssl-hep.org` with
your Helm release name and app ingress host, respectively.

## Securing the deployment with authentication
If you wish, you could deploy these values and have a ServiceX instance that
is not secured but is reachable via the public URL.
This is okay for a sneak peek, but not recommended for long-lived deployments,
since your grid certs will be usable by anyone on the Internet.

To prevent this, ServiceX supports an authentication system which requires
new users to create accounts with your ServiceX deployment by authenticating
to an OpenID Connect provider of your choice. Below we document setting it up for
Globus, but other providers can be set up with the same kind of configuration.

A system like Globus will provide authentication credentials for essentially
anyone, and you may not want all those people to have access to your instance. For
this reason, by default, there is an additional user approval step, also documented below.
However, if the authentication provider is such that getting credentials at all is
good enough to authorize the user to use ServiceX (for example, only members of a
certain experiment can authenticate), then this step can be skipped, by setting the following
in `values.yaml`:
```yaml
app:
  allowAllAfterAuth: true
```


### Setting up Open ID Connect Auth
We will illustrate setting up Open ID Connect (OIDC) authentication with the specific example of Globus as the provider, but other providers (such as the Indigo IAM used  by ATLAS and CMS, or Keycloak) will have analogous steps. In all cases you will need to obtain a Client ID and corresponding client secret, and a ``well-known configuration URL'' which ServiceX will use to configure all relevant endpoints.

OIDC Auth requires your deployment to be served over HTTPS,
so make sure you have completed the TLS section above.

Visit [developers.globus.org](https://developers.globus.org)
and select ___Register your app with Globus___.
Create a project for ServiceX and within that project click on
___Add new app___. The app name can be whatever you like.

The scopes should include:
```
openid
email
profile
```

The redirect URL will be your host followed by `/auth-callback`.
In the earlier example, the redirect would be
`https://my-release.servicex.ssl-hep.org/auth-callback`.
If you want to use port-forwarding, also include
`http://localhost:5000/auth-callback`.

Save the record.

For the configuration below, we can use the `values.yaml` or a secrets file. If it
is in the secrets, drop the `app` block.

We need to tell ServiceX to use the Globus OIDC endpoints:
```yaml
app:
  oauthMetadataURL: "https://auth.globus.org/.well-known/openid-configuration"
```

Copy the Client ID and paste this into your `values.yaml`.
```yaml
app:
  oauthClientID: <Client ID here>
```

Generate a Client Secret and paste this value into `values.yaml` as well:
```yaml
app:
  oauthClientSecret: <Client Secret here>
```

Finally, you can enable authentication in `values.yaml`:
```yaml
app:
  auth: true
  adminEmail: <your email address>
```

The system works as follows:
- New users will be required to create accounts with their Globus logins.
- Unless `allowAllAfterAuth` is enabled, new accounts will be pending, and cannot make requests until approved by a ServiceX admin. If you are using an auth provider where successful authentication implies that the user should be allowed access, it is strongly recommended to use this option, since it will significantly reduce administrator workload.
- To bootstrap the initial admin account, you must set `app.adminEmail`
to the email address associated with the administrator's Globus account.

### Enabling the Device Flow
OIDC providers may support the [device authorization grant](https://oauth.net/2/device-flow/) which enables a seamless login experience for users: all necessary token exchanges are handled in the background and user profiles are populated automatically. This is the same flow that is used by, for example, smart TVs to log into services without having to enter passwords on the device. It is *highly recommended* to set up this workflow if possible; this is possible to do on the Indigo IAM and Keycloak, but unfortunately *not* on Globus. This requires obtaining a second, "public" OIDC client ID from the same provider, which does not have a secret, and with the device authorization grant enabled (the type is known as `urn:ietf:params:oauth:grant-type:device_code`). Once this is available, set `app.oauthDeviceFlowClientID` to this client ID and the device flow will be enabled automatically. (**NOTE**: due to an issue with the Indigo IAM software, when using that please ensure that the public client has `Code challenge is accepted but not required` for `Proof key for code exchange (PKCE) challenge method` under the `Crypto` tab.) This is best paired with `allowAllAfterAuth` for completely hands-off user registration.

### Approving new accounts from Slack
If `allowAllAfterAuth` is not set and users have to be approved manually, ServiceX can send notifications of new user registrations to the Slack channel
of your choice and allow administrators to approve pending users directly from
Slack.
This is strongly recommended for convenience, as currently the only other way
to approve accounts is to manually send HTTP requests to the API server via
a tool like Postman or curl.

To set this up, complete the following steps **before deploying** ServiceX:

- Create a secure Slack channel in your workspace (suggested name: `#servicex-signups`), accessible only to developers or administrators of ServiceX.
- Go to https://api.slack.com/apps and click **Create New App**.
Fill in ServiceX as the name and choose your workspace.
If you are going to make multiple ServiceX deployments,
you may want a more descriptive name, such as "ServiceX xAOD".
- Scroll down to the App Credentials section and find your Signing Secret.
Copy this value and place it in your values file as `app.slackSigningSecret`.
- Scroll up to the feature list, click on Incoming Webhooks, and click the switch to turn them on.
- Click the **Add New Webhook to Workspace** button at the bottom, choose your signups channel, and click the **Allow** button.
- Copy the Webhook URL and store it in your values under `app.newSignupWebhook`.
- After completing the rest of the configuration, deploy ServiceX.
- Go back to the [Slack App dashboard](https://api.slack.com/apps) and choose the app you created earlier. In the sidebar, click on Interactivity & Shortcuts under Features.
- Click the switch to turn Interactivity on. In the Request URL field, enter the base URL for the ServiceX API, followed by `/slack`, e.g.
`https://my-release.servicex.ssl-hep.org/slack`. Save your changes.
- You're all set! ServiceX will now send interactive Slack notifications to your signups channel whenever a new user registers.

### Email Notifications
ServiceX can send email notifications to newly registered users via
[Mailgun](https://www.mailgun.com/) once their access has been approxed by an
administrator. To enable this, obtain a Mailgun API key and
[verified domain](https://documentation.mailgun.com/en/latest/quickstart-sending.html#verify-your-domain)
and set `app.mailgunApiKey` and `app.mailgunDomain` in your values file`.

## Scaling

We are still experimenting with various configurations for deploying a scaled-up
ServiceX.

Each request runs at most `transformer.maxWorkers` transformer pilots at once (default 20).
The orchestrator's pool manager starts pilots while files are waiting, and each pilot exits
after it has been idle for `orchestrator.pilot.idleTimeoutSeconds`. To also replace busy
pilots from time to time, for example because a science image leaks memory, set
`orchestrator.pilot.maxLifetimeSeconds`: a pilot that old finishes its file and exits.

To limit the pilots of all requests together, set `transformer.maxTotalWorkers`. Slots
go to requests in the order they arrived, and no pilot is stopped mid-file, so a new
request gets slots only once older requests need fewer. Requests that get no slot wait
in line, so size the cap for your usual load.

Temporal keeps its state in the ServiceX Postgres by default, so give Postgres persistence
and enough resources for production.

## Exposing Temporal to pilots outside the cluster

Transformer pilots talk to the Temporal frontend, which has no authentication and can only be
reached from inside the cluster. For pilots that run elsewhere, such as on HTCondor, the chart can
put an Ingress in front of it that asks for a client certificate and allows only the calls a pilot
makes. The app, the DID finders and the orchestrator keep using the internal address.

You need:

- **The [ingress-nginx](https://github.com/kubernetes/ingress-nginx) controller.** With any other
  controller the Ingress exposes nothing. The project announced the controller's retirement for
  March 2026, with no security fixes after that, so check what your site runs.
  Its `annotations-risk-level` must be `High`, the default: below that it ignores the Ingress.
- **A hostname for the pilots alone,** because nginx asks for certificates per host. The default is
  `<helm release name>-temporal.<app.ingress.host value>`. Point its DNS record at the controller.
- **Certificates,** in one of these two ways.

### With cert-manager

```yaml
orchestrator:
  pilot:
    temporal:
      ingress:
        enabled: true
        tls:
          certManager:
            enabled: true
```

cert-manager makes a private CA, the server's certificate, and the pilots' certificate, in the
Secret `<helm release name>-temporal-pilot-tls`, and renews them.

### With your own certificates

```yaml
orchestrator:
  pilot:
    temporal:
      ingress:
        enabled: true
        tls:
          secretName: temporal-server       # tls.crt, tls.key
          clientCaSecret: temporal-client-ca  # ca.crt
```

The server's certificate can come from any CA the pilots trust. **The client CA must sign nothing
but pilot certificates,** because any certificate it signed gets in. If you have to use a shared
CA, say which certificates to accept by their CN:

```yaml
        annotations:
          nginx.ingress.kubernetes.io/auth-tls-match-cn: "CN=servicex-pilot"
```

The pilots' certificate needs a CN in either case. This makes a CA and both certificates; set
`HOST` first:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj /CN=servicex-pilots-ca -keyout ca.key -out ca.crt
printf "subjectAltName=DNS:$HOST\nextendedKeyUsage=serverAuth\n" > server.ext
printf "extendedKeyUsage=clientAuth\n" > pilot.ext
for n in server pilot; do
  openssl req -newkey rsa:2048 -nodes -subj /CN=servicex-$n -keyout $n.key -out $n.csr
  openssl x509 -req -in $n.csr -days 365 -CA ca.crt -CAkey ca.key -CAcreateserial -extfile $n.ext -out $n.crt
done
kubectl create secret tls temporal-server --cert=server.crt --key=server.key
kubectl create secret generic temporal-client-ca --from-file=ca.crt
kubectl create secret generic temporal-pilot --from-file=tls.crt=pilot.crt --from-file=tls.key=pilot.key --from-file=ca.crt
```

Keep `ca.key` out of the cluster. You have to renew these certificates yourself.

### Limiting where pilots connect from

Set `ingress.allowedSourceRanges` to the site's address ranges. The controller has to see the real
client addresses (`externalTrafficPolicy: Local` on its Service, or the proxy protocol), or it
compares the load balancer's address instead.

### Sending the Kubernetes pilots through it

They don't need it, but it is the way to test it. Add:

```yaml
orchestrator:
  pilot:
    temporal:
      address: <hostname>:443
      tlsSecret: <helm release name>-temporal-pilot-tls  # or temporal-pilot
```

Pilots connected this way aren't in the worker list of Temporal's UI. If the Ingress is down for
more than about 20 seconds, a pilot that finishes a file can lose its result, and Temporal has the
file transformed again.

### Taking the pilots' logs through it

A second Ingress on the same hostname can take the logs of pilots outside the cluster to the Vector
aggregator, which writes them to `log_messages`:

```yaml
logging:
  vector:
    enabled: true
    aggregator:
      ingress:
        enabled: true
```

**ServiceX's own pilots don't use it yet:** the HTCondor jobs don't run Vector. Until they do, it is
only of use for a Vector of your own.

It needs the Temporal Ingress and has no other settings. The hostname, certificates,
`allowedSourceRanges` and `annotations` are those of `orchestrator.pilot.temporal.ingress`, so the
pilots need no other certificate. The exception is `proxy-body-size`, which is always 16m here.

It allows only the two calls that a Vector sink makes. Whoever has a pilot's certificate can add log
lines to any request, but can't read any. The aggregator checks and cuts every record, and drops
those without a valid request ID.

Don't put an Ingress of your own on this hostname. ingress-nginx takes the client-certificate
settings for the whole host from its oldest Ingress, and ignores the others' without a warning.

A Vector outside the cluster needs `tls.enabled: true` and `alpn_protocols: [h2]` in its sink. If it
reports "invalid compression flag", nginx refused the call. The HTTP status in the same message says
why: 400 or 403 for the certificate, 403 for the source range, 404 for the path, 413 for a batch over
16 MB.

## Running transformers on HTCondor

With `orchestrator.workerBackend: htcondor` the orchestrator submits each transformer pilot as a
job to an HTCondor pool, in place of a Kubernetes Job. A job runs the sidecar and the science
container under Apptainer. It brings its own files, so the worker nodes need nothing from the
cluster but network access to Temporal and the object store.

**Only the `combined_root` science image works for now,** which the uproot, uproot-raw, python and
rdataframe code generators use. It expects to run as root, which `--fakeroot` stands in for. Requests
that use the xAOD, TopCP or CMS AOD images fail.

You need:

- **A schedd that takes remote submissions,** on version 23 or later, and worker nodes with
  Apptainer, unprivileged user namespaces and outbound network access.
- **An IDTOKEN with READ and WRITE on that schedd.** The pilots run as the token's user. On a
  machine of the pool:

  ```bash
  condor_token_fetch -name <schedd> -authz READ -authz WRITE -lifetime 2592000 -token servicex
  ```

  It writes the token to `~/.condor/tokens.d/servicex`. Put it in a Secret:

  ```bash
  kubectl create secret generic htcondor-token --from-file=token=servicex
  ```

  Renew it before it expires; the orchestrator reads the Secret again for every call.
- **Temporal reachable from the worker nodes,** as in
  [the section above](#exposing-temporal-to-pilots-outside-the-cluster). The pilots' certificate
  isn't tied to a request: whoever can read it, which includes the owner of the jobs and the pool's
  administrators, can answer any ServiceX task. Use it only with a pool you trust.
- **Somewhere to write:** the object store at an address the worker nodes can reach
  (`objectStore.publicURL`, or `minio.apiIngress`), a directory that they share, or both.

```yaml
orchestrator:
  workerBackend: htcondor
  pilot:
    temporal:
      address: <temporal hostname>:443
      tlsSecret: <helm release name>-temporal-pilot-tls
      ingress:
        enabled: true
        tls:
          certManager:
            enabled: true
  htcondor:
    collector: condor.example.org
    schedd: schedd.example.org
    tokenSecret: htcondor-token
objectStore:
  publicURL: minio.example.org
```

The orchestrator checks the token when it starts, and exits with the reason if the schedd refuses it
or can't be reached. The rest of `orchestrator.htcondor` is in [the reference](reference.md).

### Images

By default each pilot pulls both images with `docker://`, which can take several minutes. To avoid
that, convert them once, to a directory the worker nodes can read, and point the template at it:

```yaml
  htcondor:
    imageTemplate: /shared/servicex-images/{slug}.sif
```

`{slug}` is the image's name with `/`, `:` and `@` replaced by `_`:

```bash
apptainer pull sslhep_servicex_sidecar_transformer_develop.sif docker://sslhep/servicex_sidecar_transformer:develop
```

Every new tag of the sidecar or the science image needs its file before you deploy it, or the pilots go
on hold with `no image at ...` in their log. A tag that moves, like `develop`, has to be converted
again. `{image}` is the name as it is, for a site with the images on CVMFS.

### Results in a directory

Requests with `result-destination: volume` can write to a directory that the worker nodes share and
the token's user can write to, such as a home directory:

```yaml
  htcondor:
    resultsDir: /home/<user>/servicex-results
```

Each request gets the subdirectory `<request id>`, which ServiceX never deletes. Without `resultsDir`
the app refuses that destination. With it you can do without an object store
(`objectStore.enabled: false`), and then the app refuses `object-store`.

### Grid proxy

Each job carries a copy of the `x509-proxy` Secret's proxy, which isn't renewed while it waits or
runs. A pilot takes no more files in the last hour of its proxy, finishes the one it holds, and the
orchestrator launches another with a fresh one. A job that has waited in the queue that long is
removed. `orchestrator.pilot.maxLifetimeSeconds` still applies, if it is shorter.

### Looking at the pilots

The request's log grid says what became of its pilots: how many wait for a machine, where each one
runs, and why one failed. The orchestrator looks every 30 seconds, so it misses what comes and goes
in between. For the pilots' own logs, set a directory that the worker nodes share and the token's user
can write to:

```yaml
  htcondor:
    logsDir: /home/<user>/servicex-logs
```

Each pilot copies its log, with the science container's output, to
`<request id>/<pilot name>.log` there as it runs. ServiceX never deletes these files. A job that never
starts on a machine has none.

**Without `logsDir`, the logs are gone once the request completes,** because its jobs are removed. The
log grid doesn't have them. Until then, on a machine of the pool, this lists a request's jobs:

```bash
condor_q -name <schedd> -constraint 'ServiceXRequestId == "<request id>"' -af:jh JobStatus RemoteHost HoldReason
```

`condor_tail -name <schedd> <job>` shows the end of a running pilot's log. Once the pilot has failed
or finished, the log is in the job's spool directory on the schedd's machine:

```bash
cat "$(condor_q -name <schedd> <job> -af Iwd)/pilot.out"
```

`condor_history` shows the jobs of a request that has completed:

```bash
condor_history -name <schedd> -constraint 'ServiceXRequestId == "<request id>"' -af:jh JobStatus LastRemoteHost RemoteWallClockTime
```

While its request is running, a pilot that fails stays on hold for `orchestrator.htcondor.holdSeconds`
(5 minutes), and a finished one stays for `finishedSeconds` (10 minutes). Raise them while you look into
a problem, but not for good: the spool directory also holds the object store's credentials. They are
never in the job's environment, which every user of the schedd can see.

The transformation page shows 0 workers for now.

## Using SealedSecrets to Keep All Config In GitHub
We use Bitnami's Sealed Secrets Controller to allow us to check all of the
config into GitHub.

Install sealed secrets helm chart
```bash
 helm repo add sealed-secrets https://bitnami-labs.github.io/sealed-secrets
 helm install sealed-secrets --namespace kube-system sealed-secrets/sealed-secrets
```

You will need the `kubeseal` command on your computer. Follow instructions for
[the various options](https://github.com/bitnami-labs/sealed-secrets#homebrew)

Create a secrets file using the [example_secrets.yaml](example_secrets.yaml).
Encrypt it using kubeseal with
```console
cat deployed_values/dev-secrets.yaml | kubeseal --controller-namespace kube-system --controller-name sealed-secrets --format yaml > deployed_values/dev-sealed-secrets.yaml
```

You can safely check `dev-sealed-secrets.yaml` into GitHub. When you deploy
that file into the cluster, it will be unsealed and turned into a plaintext secret
that can be mounted into the App's deployment as env vars.

## Data Lifecycle Service
A Kubernetes Cron job can be deployed to the cluster to handle periodic data lifecycle operations to clear out old
transforms and their results.

The lifecycle manager is enabled by setting `dataLifecycle.enabled` to true. The schedule for the job to run is
specified with a cron-style string in `dataLifecycle.schedule`. See the
[K8s cron documentation](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/#cron-schedule-syntax))
for instructions creating this schedule string.

Each time the operation runs it will delete transforms that are older than the retention policy set in
`dataLifecycle.retention`. This is specified in the time delta strings as used by the `date` command. Complete
documentation on this can be found in the
[date reference](https://www.geeksforgeeks.org/date-command-linux-examples/#4-how-to-display-past-dates). The
default is _7 days ago_.

Even with the retention policy, it's possible that the cache will grow beyond allocated storage. You can also
specify `dataLifecycle.maxDesiredCacheSize` as a maximum size you want to keep the cache at. When the lifecycle
runs it will keep going beyond the retention date to delete as many transforms as needed to get the system back
down below this threshold. It deletes the oldest transforms first. This is specified as a string with units of
`Mb`, `Gb`, or `Tb` in the string.
