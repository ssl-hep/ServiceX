# EWKit code generator

Runs [EWKit](https://gitlab.cern.ch/atlas-physics/hmbs/ewk/EWKit) in ServiceX: ntuples for EW SUSY
analyses, made from DAODs with the ATLAS CP Algorithms. Each input file gives one ROOT file with
the ntuple and the cutflow and metadata histograms.

## Query

A JSON object:

| Key | | |
|---|---|---|
| `analysis` | required | The analysis's name in EWKit's `data` directory |
| `config` | required | The text of its YAML config |
| `base_config` | if `config` has an `Extend` line | The text of the config that it names |
| `max_events` | -1 | For each input file. -1: all |
| `systematics` | null | `true`: `--doSys`, `false`: `--noSys`, null: what the config says |
| `no_filter` | false | `--noFilter` |
| `no_thinning` | false | `--noThinning` |
| `image` | the deployment's | The science image |

Anything else is refused. The config comes with the request, not from the image, so that the
request records what was run. `analysis` is required even so: EWKit changes the config of some
analyses (DiTaus, CompressedSleptons, SleptonWjetFF) by their name.

The Python client has no class for this yet, but takes the query as a string:

```python
import json
from pathlib import Path

from servicex import Sample, ServiceXSpec, dataset, deliver

ewkit = Path("EWKit")
query = {
    "analysis": "RadiativeDecays",
    "config": (ewkit / "data/RadiativeDecays/config.yaml").read_text(),
    "systematics": False,
    "image": "sslhep/ewkit:<tag>",
}
spec = ServiceXSpec(Sample=[Sample(
    Name="signal",
    Dataset=dataset.Rucio("<scope:name of a DAOD_PHYS dataset>"),
    NFiles=1,
    Codegen="ewkit",
    Query=json.dumps(query),
)])
print(deliver(spec))
```

## What it generates

| File | |
|---|---|
| `transform_single_file.py` | Runs EWKit on one input file, in an empty directory in `/tmp` |
| `ewkit_run.py` | `EWRun.py`, but with both `--analysis` and a config of its own |
| `config.yaml`, `base_config.yaml` | The request's configs |
| `ewkit_options.json` | The options of `EWRun.py` |

`ewkit_run.py` overrides `EWRunScript.modifyParserArguments`. If that method changes in EWKit, this
may have to change too. It also refuses an AnalysisBase that is too old to call that method: EWKit
compiles and runs in 25.2.74, but without its own changes to the config.

## Science image

The AnalysisBase release that EWKit's `setup_scripts/initial_setup.sh` uses, with EWKit compiled in, `nc` with `-U`, `jq` and the grid's CA certificates. A login
shell has to set up the release and EWKit. There is no public image, so the generator is off by
default (`codeGen.ewkit.enabled`). On HTCondor an Apptainer file is enough: see
`orchestrator.htcondor.imageTemplate`, and set `app.validateTransformerImage: false`, because the
image is in no registry.

## Development

    poetry install --no-root --with=test
    poetry run flake8
    poetry run pytest
