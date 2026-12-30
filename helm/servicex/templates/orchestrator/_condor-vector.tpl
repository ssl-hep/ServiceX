{{/*
The config of the Vector in each HTCondor job (temporal-migration-plan §4.6). The
orchestrator sends it along with the job, and condor_pilot.sh runs Vector with it. Three
sources feed one sink:
  sidecar_logs  - JSON over a Unix socket from the python transformer sidecar
  science_logs  - the science container's stdout, in the chunks that watch.sh writes
  wrapper_logs  - condor_pilot.sh's own lines
The paths are those that condor_pilot.sh binds: keep the two in step. The certificate's
files are gone once Vector has started, see start_vector there.
*/}}
{{- define "servicex.condor.vectorConfig" -}}
{{- $v := .Values.logging.vector -}}
data_dir: /vector-data-dir
sources:
  # A socket and not a port: the jobs share the host's network, so two on one node
  # would collide
  sidecar_logs:
    type: socket
    mode: unix_stream
    path: /run/servicex-vector/vector.sock
    decoding:
      codec: json
  {{- include "servicex.vector.scienceLogsSource" . | nindent 2 }}
  wrapper_logs:
    type: file
    include:
      - /var/log/servicex/condor_pilot.log
    read_from: beginning
transforms:
  # A failed file's record has the whole science log in log_body. The Ingress refuses a
  # batch over 16 MB, Vector tries it again and again, and what comes after it waits. This
  # is the aggregator's own limit (pilot_events), so nothing more is lost.
  sidecar_events:
    type: remap
    inputs: [sidecar_logs]
    source: |
      if is_object(.extra) && length(encode_json(.extra)) > 32768 {
        log_body = string(.extra.log_body) ?? ""
        if length(log_body) > 16384 {
          .extra.log_body = "..." + slice!(log_body, -16384)
        }
      }
  {{- include "servicex.vector.scienceEventsTransform" . | nindent 2 }}
  # condor_pilot.sh writes "<time> <level> <message>"
  wrapper_events:
    type: remap
    inputs: [wrapper_logs]
    source: |
      line = to_string(.message) ?? ""
      parts = parse_regex(line, r'^(?P<time>\S+) (?P<level>[A-Z]+) (?P<message>.*)$') ??
        {"time": format_timestamp!(now(), format: "%+"), "level": "INFO", "message": line}
      . = {
        "timestamp": parts.time,
        "level": parts.level,
        "logger": "condor_pilot",
        "instance": "{{ .Release.Name }}",
        "component": "condor_pilot",
        "message": parts.message,
        "request_id": "${REQUEST_ID}",
        "extra": {
          "place": {
            "pod": "${POD_NAME-unknown}",
            "host": "${HOST_NAME-unknown}"
          }
        }
      }
sinks:
  aggregator:
    type: vector
    inputs: [sidecar_events, science_events, wrapper_events]
    address: https://{{ .Values.orchestrator.htcondor.vector.address | default (printf "%s:443" (include "servicex.temporal.ingressHost" .)) }}
    compression: true
    tls:
      enabled: true           # without it the rest of this block is ignored
      alpn_protocols: [h2]    # without it nginx and Vector don't agree on HTTP/2
      crt_file: /etc/temporal-tls/tls.crt
      key_file: /etc/temporal-tls/tls.key
      {{- with .Values.orchestrator.pilot.temporal.tlsCaKey }}
      ca_file: /etc/temporal-tls/{{ . }}
      {{- end }}
    batch:
      max_events: {{ $v.batch.maxEvents }}
      max_bytes: 4000000      # before compression
      timeout_secs: {{ $v.batch.timeoutSecs }}
    request:
      # About 10 minutes, with waits of up to 30 s. By default it never gives up, and a
      # batch that the other side refuses would hold up all later ones.
      retry_attempts: 45
    # When the aggregator is away for long, Vector drops logs and goes on reading, and
    # deleting, the science log's chunks
    buffer:
      type: disk
      max_size: 268435488     # bytes. Vector's minimum.
      when_full: drop_newest
{{- end -}}
