import io
import json

import pytest

from schema_analyzer import cli
from schema_analyzer.defaults import TOOL_ERROR_EXIT_CODE
from schema_analyzer.tool import run_tool


def test_cli_returns_2_on_error_and_writes_json(monkeypatch, capsys):
    # Force stdin to be an invalid request (missing operation)
    monkeypatch.setattr("sys.stdin", type("S", (), {"read": lambda self: json.dumps({"contractVersion": "1"})})())
    rc = cli.main([])
    out = capsys.readouterr().out
    assert rc == 2
    data = json.loads(out)
    assert data["ok"] is False


def _main(monkeypatch, capsys, stdin, *argv):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    rc = cli.main(list(argv))
    return rc, capsys.readouterr().out


@pytest.mark.parametrize("request_json", ["[1]", "null", '"analyze"', "3"])
def test_a_request_that_is_not_an_object_is_refused_not_a_crash(monkeypatch, capsys, request_json):
    rc, out = _main(monkeypatch, capsys, request_json)
    assert rc == TOOL_ERROR_EXIT_CODE
    assert json.loads(out)["error"] == {"code": "INVALID_REQUEST", "message": "the request must be a JSON object"}
    assert run_tool(json.loads(request_json)) == json.loads(out)


def test_a_request_that_is_not_json_gets_an_error_response(monkeypatch, capsys):
    rc, out = _main(monkeypatch, capsys, "{not json")
    assert rc == TOOL_ERROR_EXIT_CODE
    resp = json.loads(out)
    assert (resp["ok"], resp["error"]["code"]) == (False, "INVALID_REQUEST")
    assert resp["error"]["message"].startswith("Invalid JSON: ")


@pytest.mark.parametrize("content", [None, b"\xff\xfe"])
def test_an_unreadable_request_file_is_named(tmp_path, content):
    path = tmp_path / "request.json"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(SystemExit, match=r"--request: cannot read .*request\.json"):
        cli.main(["--request", str(path)])


@pytest.mark.parametrize("option", ["--prior-run", "--declared-references"])
def test_an_option_file_that_is_missing_or_not_json_is_named(tmp_path, option):
    path = tmp_path / "in.json"
    argv = ["analyze", "--url", "http://x:8529", "--database", "d", "--password", "p", option, str(path)]
    with pytest.raises(SystemExit, match=rf"{option}: cannot read .*in\.json"):
        cli.main(argv)
    path.write_text("{", encoding="utf-8")
    with pytest.raises(SystemExit, match=rf"{option}: .*in\.json is not valid JSON"):
        cli.main(argv)


@pytest.mark.parametrize("before", [True, False])
def test_out_and_pretty_work_on_either_side_of_the_subcommand(monkeypatch, capsys, tmp_path, before):
    monkeypatch.setattr(cli, "run_tool", lambda req: {"ok": True, "result": {"snapshot": {"collections": []}}})
    out = tmp_path / "snapshot.json"
    shared = ["--out", str(out), "--pretty"]
    command = ["snapshot", "--url", "http://x:8529", "--database", "d", "--password", "p"]
    assert cli.main([*shared, *command] if before else [*command, *shared]) == 0
    assert capsys.readouterr().out == ""
    assert out.read_text(encoding="utf-8").strip() == '{\n  "collections": []\n}'


@pytest.mark.parametrize("argv", [["-v", "snapshot"], ["snapshot", "-v"], ["-v", "eval"], ["eval", "-v"], ["snapshot"]])
def test_verbose_works_on_either_side_of_the_subcommand(monkeypatch, argv):
    seen = []
    monkeypatch.setattr(cli, "_cmd_connect", lambda args: seen.append(args.verbose) or 0)
    monkeypatch.setattr(cli, "_cmd_eval", lambda args: seen.append(args.verbose) or 0)
    monkeypatch.setattr(cli.logging, "basicConfig", lambda **kw: None)
    cli.main(argv)
    assert seen == ["-v" in argv]
