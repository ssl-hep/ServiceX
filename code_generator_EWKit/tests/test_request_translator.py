import json
from pathlib import Path

import pytest
from requests_toolbelt.multipart import decoder
from ruamel.yaml import YAML

import ewkit_code_generator
from ewkit_code_generator.request_translator import EWKitTranslator
from servicex_codegen.code_generator import GenerateCodeException

CONFIG = "CommonServices:\n  runSystematics: False\nOutput: {treeName: analysis}\n"
MINIMAL = {"analysis": "RadiativeDecays", "config": CONFIG}


def generate(tmp_path, **query):
    return EWKitTranslator().generate_code(json.dumps(query), str(tmp_path))


def options(result):
    return json.loads(Path(result.output_dir, "ewkit_options.json").read_text())


def test_minimal_query(tmp_path):
    result = generate(tmp_path, **MINIMAL)

    assert {path.name for path in Path(result.output_dir).iterdir()} == {
        "transform_single_file.py",
        "ewkit_run.py",
        "config.yaml",
        "ewkit_options.json",
        "transformer_capabilities.json",
    }
    assert Path(result.output_dir, "config.yaml").read_text() == CONFIG
    assert options(result) == [
        "--analysis",
        "RadiativeDecays",
        "--max-events",
        "-1",
        "--merge-output-files",
    ]
    assert result.image is None


def test_options_and_image(tmp_path):
    result = generate(
        tmp_path,
        **MINIMAL,
        max_events=100,
        no_filter=True,
        no_thinning=True,
        image="sslhep/ewkit:v1-1",
    )
    assert options(result)[2:] == [
        "--max-events",
        "100",
        "--merge-output-files",
        "--noFilter",
        "--noThinning",
    ]
    assert result.image == "sslhep/ewkit:v1-1"


@pytest.mark.parametrize(
    "systematics, expected", [(True, ["--doSys"]), (False, ["--noSys"]), (None, [])]
)
def test_systematics(tmp_path, systematics, expected):
    result = generate(tmp_path, **MINIMAL, systematics=systematics)
    assert [o for o in options(result) if o.endswith("Sys")] == expected


def test_extend_points_at_the_base_config_sent(tmp_path):
    config = "# ours\nExtend: '../RadiativeDecays/config.yaml'  # theirs\nMuons: []\n"
    result = generate(
        tmp_path, analysis="RadiativeCSE", config=config, base_config=CONFIG
    )

    sent = Path(result.output_dir, "config.yaml").read_text()
    assert sent == "# ours\nExtend: base_config.yaml\nMuons: []\n"
    assert YAML(typ="safe").load(sent)["Extend"] == "base_config.yaml"
    assert Path(result.output_dir, "base_config.yaml").read_text() == CONFIG


@pytest.mark.parametrize(
    "change, message",
    [
        ({"analysis": None}, "needs analysis"),
        ({"config": ""}, "needs config"),
        ({"analysis": "../x"}, "data directory"),
        ({"analysis": 3}, "analysis has to be str"),
        ({"runner": "rm"}, "Unknown in an EWKit query: runner"),
        ({"max_events": True}, "max_events has to be int"),
        ({"max_events": 0}, "positive"),
        ({"systematics": "no"}, "systematics has to be bool or null"),
        ({"no_filter": None}, "no_filter has to be bool"),
        ({"image": 1}, "image has to be str or null"),
        ({"config": "a: [1"}, "config isn't valid YAML"),
        ({"config": "just text"}, "YAML mapping"),
        ({"config": "Extend: a.yaml\n"}, "send the config it names as base_config"),
        ({"base_config": "a: 1"}, "only for a config with an Extend line"),
        ({"config": "Extend: a\n", "base_config": "Extend: b\n"}, "only one"),
        ({"config": "{Extend: a}", "base_config": "b: 1"}, "line of its own"),
    ],
)
def test_bad_queries(tmp_path, change, message):
    with pytest.raises(GenerateCodeException, match=message):
        generate(tmp_path, **{**MINIMAL, **change})


@pytest.mark.parametrize("query", ["", "not json", "[1]"])
def test_not_an_object(tmp_path, query):
    with pytest.raises(GenerateCodeException):
        EWKitTranslator().generate_code(query, str(tmp_path))


def test_service(tmp_path):
    client = ewkit_code_generator.create_app(
        {
            "TRANSFORMER_SCIENCE_IMAGE": "sslhep/ewkit:default",
            "GENERATED_CODE_ROOT": str(tmp_path),
        }
    ).test_client()

    response = client.post(
        "/servicex/generated-code",
        json={"code": json.dumps(MINIMAL), "request_id": "a-request"},
    )
    assert response.status_code == 200
    parts = decoder.MultipartDecoder(response.data, response.content_type).parts
    assert [part.text for part in parts] == [
        "sslhep/ewkit:default",
        "python",
        "/generated/transform_single_file.py",
    ]
    assert (tmp_path / "a-request/generated/ewkit_run.py").is_file()

    response = client.post("/servicex/generated-code", json={"code": "{}"})
    assert response.status_code == 500
    assert "needs analysis and config" in response.get_json()["Message"]
