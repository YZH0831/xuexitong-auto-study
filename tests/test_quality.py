"""Challenge maintenance checks with synthetic reports and archives."""
import zipfile
from xml.etree import ElementTree as ET

import pytest

from maintenance import checks


@pytest.mark.parametrize("fault", [
    "missing", "extra", "duplicate", "failure", "error", "skip", "xfail", "hidden-history",
])
def test_reject_bad_execution_evidence(tmp_path, fault):
    xml = tmp_path / "suite.xml"
    suite = ET.Element("testsuite")
    one = ET.SubElement(suite, "testcase", classname="tests.test_demo", name="test_first")
    two = ET.SubElement(suite, "testcase", classname="tests.test_demo.Win", name="test_second")
    inventory = {"tests/test_demo.py::test_first": "all",
                 "tests/test_demo.py::Win::test_second": "windows"}
    history = {"tests/test_demo.py::test_first": "F01"}

    def assess(windows=True):
        ET.ElementTree(suite).write(xml)
        return checks.assess(xml, inventory, history, windows=windows)

    assert assess()["ok"]
    if fault == "missing":
        suite.remove(one)
    elif fault in ("extra", "duplicate"):
        name = "test_unlisted" if fault == "extra" else "test_first"
        ET.SubElement(suite, "testcase", classname="tests.test_demo", name=name)
    elif fault in ("failure", "error"):
        ET.SubElement(one, fault)
    elif fault == "skip":
        ET.SubElement(two, "skipped", type="pytest.skip")
        assert assess(windows=False)["ok"]
    elif fault == "hidden-history":
        inventory["tests/test_demo.py::test_first"] = "windows"
        ET.SubElement(one, "skipped", type="pytest.skip")
        assert not assess(windows=False)["ok"]
    else:
        ET.SubElement(two, "skipped", type="pytest.xfail")
        assert not assess(windows=False)["ok"]
    assert not assess()["ok"]


@pytest.mark.parametrize("fault", ["extra", "missing", "duplicate", "manifest", "tamper", "secret", "tag"])
def test_archive_rejected_before_execution(monkeypatch, tmp_path, fault):
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    monkeypatch.setattr(checks, "HERE", tmp_path)
    version = checks.__version__
    (tmp_path / "VERSION").write_text(version, encoding="utf-8")
    (tmp_path / "distribution.txt").write_text("fixture.txt\n", encoding="utf-8")
    content = b"api_key: " + b"A" * 24 if fault == "secret" else b"sample"
    (tmp_path / "fixture.txt").write_bytes(content)
    dest = tmp_path / "fixture.zip"
    prefix = f"chaoxing-auto-study-v{version}/"
    with zipfile.ZipFile(dest, "w") as z:
        z.writestr(prefix + "DISTRIBUTION-FILES.txt", "" if fault == "manifest" else "fixture.txt\n")
        if fault != "missing":
            z.writestr(prefix + "fixture.txt", b"changed" if fault == "tamper" else content)
        if fault == "extra":
            z.writestr(prefix + "state/private.txt", b"fixture")
        if fault == "duplicate":
            with pytest.warns(UserWarning):
                z.writestr(prefix + "fixture.txt", content)
    with pytest.raises(ValueError):
        checks.verify_archive(dest, tag="v0.invalid" if fault == "tag" else "v" + version)


@pytest.mark.parametrize("condition", ["success", "failure", "interrupt"])
def test_publish_token_never_enters_git_arguments(monkeypatch, capsys, condition):
    import base64
    from types import SimpleNamespace
    from tools import publish

    repo = "https://example.invalid/owner/project.git"
    value = "fixture-" + "A" * 20
    encoded = base64.b64encode(("x-access-token:" + value).encode()).decode()
    monkeypatch.setenv("GITHUB_TOKEN", value)
    monkeypatch.setattr(publish.sys, "argv", ["publish.py", "--repo", repo])
    commands = []

    def simulate(cmd, **kwargs):
        commands.append(cmd)
        if "push" in cmd:
            if condition == "interrupt":
                raise KeyboardInterrupt()
            assert encoded in str(kwargs["env"])
            return SimpleNamespace(returncode=int(condition == "failure"), stdout=value, stderr=encoded)
        text = "main" if "--abbrev-ref" in cmd else ""
        return SimpleNamespace(returncode=0, stdout=text, stderr="")

    monkeypatch.setattr(publish, "run", simulate)
    if condition == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            publish.main()
    else:
        assert publish.main() == (0 if condition == "success" else 2)
    assert any("push" in cmd for cmd in commands)
    assert any("remote" in cmd and repo in cmd for cmd in commands)
    output = capsys.readouterr()
    for secret in (value, encoded):
        assert secret not in str(commands) + output.out + output.err


def test_push_rejects_embedded_credentials_before_changing_origin(monkeypatch):
    from tools import publish

    monkeypatch.setattr(publish, "git", lambda *a, **kw: pytest.fail("unexpected Git change"))
    assert publish.push_branch("https://sample:synthetic@example.invalid/r", "main", "") == 1
