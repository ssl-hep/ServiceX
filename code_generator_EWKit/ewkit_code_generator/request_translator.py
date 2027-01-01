import hashlib
import json
import os
import shutil
from pathlib import Path

from ewkit_code_generator.query import EWKitQuery
from servicex_codegen.code_generator import (
    CodeGenerator,
    GenerateCodeException,
    GeneratedFileResult,
)

TEMPLATES = Path(__file__).parent / "templates"


class EWKitTranslator(CodeGenerator):
    """Turns a request into the files that a job runs:

    transform_single_file.py        runs EWKit on one input file
    ewkit_run.py                    EWRun.py, with the request's config
    config.yaml, base_config.yaml   the request's configs
    ewkit_options.json              the options of EWRun.py
    transformer_capabilities.json   what the sidecar has to know
    """

    def generate_code(self, query, cache_path: str) -> GeneratedFileResult:
        if not query:
            raise GenerateCodeException("Requested codegen for an empty string.")
        ewkit_query = EWKitQuery.from_json(query)

        query_hash = hashlib.md5(query.encode(), usedforsecurity=False).hexdigest()
        output_dir = Path(cache_path, query_hash)
        output_dir.mkdir(parents=True, exist_ok=True)

        for template in TEMPLATES.glob("*.py"):
            shutil.copyfile(template, output_dir / template.name)
        for name, text in ewkit_query.config_files().items():
            (output_dir / name).write_text(text)
        (output_dir / "ewkit_options.json").write_text(
            json.dumps(ewkit_query.ewrun_options())
        )
        shutil.copyfile(
            os.environ.get(
                "CAPABILITIES_PATH", "/home/servicex/transformer_capabilities.json"
            ),
            output_dir / "transformer_capabilities.json",
        )
        return GeneratedFileResult(query_hash, str(output_dir), ewkit_query.image)
