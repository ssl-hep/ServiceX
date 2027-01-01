"""What a request for EWKit may say, and how it becomes options of EWRun.py."""

import json
import re
from dataclasses import dataclass, fields
from typing import Optional

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from servicex_codegen.code_generator import GenerateCodeException

# What the generated files are called. The config names its base by it.
BASE_CONFIG_FILE = "base_config.yaml"

ANALYSIS_NAME = re.compile(r"[A-Za-z0-9_]+")
EXTEND_LINE = re.compile(r"^Extend[ \t]*:.*$", re.MULTILINE)


@dataclass(frozen=True)
class EWKitQuery:
    """The request's selection: a JSON object with these keys."""

    # The name in EWKit's data directory. EWRunScript changes the config of some analyses
    # by it, so leaving it out could give another selection, with no error.
    analysis: str
    # The text of the analysis's YAML config
    config: str
    # The text of the config that `config` names with `Extend:`
    base_config: Optional[str] = None
    # Per input file. -1: all
    max_events: int = -1
    # None: what the config says
    systematics: Optional[bool] = None
    no_filter: bool = False
    no_thinning: bool = False
    # The science image. None: the deployment's default
    image: Optional[str] = None

    @classmethod
    def from_json(cls, text: str) -> "EWKitQuery":
        try:
            values = json.loads(text)
        except ValueError as error:
            raise GenerateCodeException(f"The EWKit query isn't JSON: {error}")
        if not isinstance(values, dict):
            raise GenerateCodeException("The EWKit query has to be a JSON object")

        known = [field.name for field in fields(cls)]
        unknown = sorted(set(values) - set(known))
        if unknown:
            raise GenerateCodeException(
                f"Unknown in an EWKit query: {', '.join(unknown)}. "
                f"It can have {', '.join(known)}"
            )
        missing = [name for name in ("analysis", "config") if not values.get(name)]
        if missing:
            raise GenerateCodeException(
                f"The EWKit query needs {' and '.join(missing)}"
            )

        query = cls(**values)
        query._check()
        return query

    def _check(self) -> None:
        def require(name: str, *types: type) -> None:
            value = getattr(self, name)
            # True is an int too
            is_bool = isinstance(value, bool) and bool not in types
            if is_bool or not isinstance(value, types):
                expected = " or ".join(
                    "null" if t is type(None) else t.__name__ for t in types
                )
                raise GenerateCodeException(f"{name} has to be {expected}")

        none = type(None)
        require("analysis", str)
        require("config", str)
        require("base_config", str, none)
        require("max_events", int)
        require("systematics", bool, none)
        require("no_filter", bool)
        require("no_thinning", bool)
        require("image", str, none)

        if not ANALYSIS_NAME.fullmatch(self.analysis):
            raise GenerateCodeException(
                f"analysis has to be a name in EWKit's data directory, not {self.analysis!r}"
            )
        if self.max_events != -1 and self.max_events < 1:
            raise GenerateCodeException("max_events has to be positive, or -1 for all")

        extends = "Extend" in _blocks("config", self.config)
        if extends and self.base_config is None:
            raise GenerateCodeException(
                "config has an Extend line, so send the config it names as base_config"
            )
        if self.base_config is not None:
            if not extends:
                raise GenerateCodeException(
                    "base_config is only for a config with an Extend line"
                )
            if "Extend" in _blocks("base_config", self.base_config):
                raise GenerateCodeException(
                    "base_config has an Extend line too. EWKit follows only one"
                )
            if len(EXTEND_LINE.findall(self.config)) != 1:
                raise GenerateCodeException(
                    "config has to have its Extend on one line of its own"
                )

    def config_files(self) -> dict[str, str]:
        """The configs to send, by file name. They lie side by side, whatever their
        directories in EWKit, so the config's Extend line changes."""
        if self.base_config is None:
            return {"config.yaml": self.config}
        return {
            "config.yaml": EXTEND_LINE.sub(f"Extend: {BASE_CONFIG_FILE}", self.config),
            BASE_CONFIG_FILE: self.base_config,
        }

    def ewrun_options(self) -> list[str]:
        """The options of EWRun.py that are the same for every input file"""
        options = ["--analysis", self.analysis, "--max-events", str(self.max_events)]
        # The cutflow and metadata histograms in the same file, as on the grid
        options.append("--merge-output-files")
        if self.systematics is not None:
            options.append("--doSys" if self.systematics else "--noSys")
        if self.no_filter:
            options.append("--noFilter")
        if self.no_thinning:
            options.append("--noThinning")
        return options


def _blocks(name: str, text: str) -> dict:
    yaml = YAML(typ="safe", pure=True)
    yaml.allow_duplicate_keys = True  # as in EWKit, where the last one counts
    try:
        blocks = yaml.load(text)
    except YAMLError as error:
        raise GenerateCodeException(f"{name} isn't valid YAML: {error}")
    if not isinstance(blocks, dict):
        raise GenerateCodeException(f"{name} has to be a YAML mapping of config blocks")
    return blocks
