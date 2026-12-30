{{/*
The parts of a transformer pilot's Vector config that both kinds of pilot use: Kubernetes'
(app/transformer-vector-configmap.yaml) and HTCondor's (orchestrator/_condor-vector.tpl).
Render them with `nindent 6`.
*/}}

{{/* The science container's output, from the chunks that watch.sh writes */}}
{{- define "servicex.vector.scienceLogsSource" -}}
# Left on Vector's default fingerprint, a checksum of each file's first
# line. That is only safe because watch.sh writes a unique header as
# the first line of every chunk (dropped again in science_events).
# Without it, chunks that start with the same output share one
# fingerprint, and Vector skips the start of the new chunk with no
# error. device_and_inode is not a substitute. Chunks are created
# while old ones are being deleted, so a new chunk can get a deleted
# chunk's inode while Vector still has that chunk's read position and
# lose its first lines.
science_logs:
  type: file
  include:
    - {{ .Values.transformer.outputDir }}/*/science.*.log
  read_from: beginning
  remove_after_secs: {{ .Values.logging.vector.transformer.scienceLogRemoveAfterSecs }}
  # A Python traceback, with the exceptions chained to it, is one event.
  # Every other line is still an event of its own. Groups are kept per
  # file, so two chunks never end up in one.
  #
  # An exception's message can run over several unindented lines
  # (uproot's do), so a group can't end at the first unindented line.
  # It ends at a line that clearly starts a new log record - from
  # Athena/EventLoop, from ROOT, or with a date - or once the file has
  # been quiet for timeout_ms. That has to stay above 2048, the longest
  # Vector sleeps between two reads of a file, or a traceback that
  # straddles two reads is split.
  multiline:
    start_pattern: '^\s*(\+ Exception Group )?Traceback \(most recent call last\):'
    mode: halt_before
    condition_pattern: '^([\w:.]*\w\s+(VERBOSE|DEBUG|INFO|WARNING|ERROR|FATAL)\s|(Info|Warning|Error|SysError|Fatal) in <|\d{4}-\d{2}-\d{2}[ T])'
    timeout_ms: 3000
{{- end -}}

{{/* Its lines as log records. Vector fills in the ${VAR}s from its environment. */}}
{{- define "servicex.vector.scienceEventsTransform" -}}
science_events:
  type: remap
  inputs: [science_logs]
  source: |
    msg = to_string(.message) ?? ""
    # watch.sh starts every chunk with a "servicex-chunk <name>" line.
    # The line has no log content. It is there so that each chunk's
    # first line, which is what science_logs fingerprints by default, is
    # unique, so Vector never confuses two chunks that start with the
    # same output. Abort here so the line never reaches the sink; remap
    # drops aborted events by default (drop_on_abort).
    if starts_with(msg, "servicex-chunk ") {
      abort
    }
    # Science stdout is unstructured, so severity is a guess. Ordinary
    # lines are DEBUG so they stay out of the way at the default filter.
    # A traceback arrives here as one message and is an ERROR as a whole.
    # No leading word boundary, so PascalCase exception names
    # (ValueError, KeyError) match; the trailing one keeps
    # "errors"/"terrorist" from matching. Over-flagging is the safer
    # failure here: the request page's log filter is a minimum severity,
    # so a DEBUG-classified stack trace would be invisible to anyone
    # filtering for errors.
    lvl = "DEBUG"
    if match(msg, r'(?i)(error|exception|fatal|critical|traceback)\b') {
      lvl = "ERROR"
    }
    . = {
      "timestamp": format_timestamp!(now(), format: "%+"),
      "level": lvl,
      "logger": "science",
      "instance": "{{ .Release.Name }}",
      "component": "science",
      "message": msg,
      "request_id": "${REQUEST_ID}",
      "extra": {
        "place": {
          "pod": "${POD_NAME-unknown}",
          "host": "${HOST_NAME-unknown}"
        }
      }
    }
{{- end -}}
