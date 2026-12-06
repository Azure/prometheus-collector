import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "scan"))

import scan_qualys


def test_xml_findings_fill_missing_enrichment_and_comparison(tmp_path):
    baseline, candidate = tmp_path / "baseline", tmp_path / "candidate"
    instance = {
        "package": "example/module", "installed_version": "v1", "required_version": "v2",
        "language": "Go", "installed_location": "Files/opt/telegraf/telegraf.exe",
    }
    for directory, qids in ((baseline, (101, 102)), (candidate, (102, 103))):
        directory.mkdir()
        (directory / "result.xml").write_text(
            "<HOST><PARTIAL_REPORT_FLAG>false</PARTIAL_REPORT_FLAG><SCA_SCAN_ENABLED>true</SCA_SCAN_ENABLED>"
            "<OS>Windows Server 2022</OS><VULNSIGS_VERSION>sig</VULNSIGS_VERSION>"
            "<AGENT_MANIFEST_VERSION>manifest</AGENT_MANIFEST_VERSION>"
            "<REPORT_GENERATED_DATE>now</REPORT_GENERATED_DATE>"
            + "".join(
                f'<VULN><QID>{qid}</QID><FLAGS>n,v</FLAGS><RESULT>module evidence</RESULT>'
                '<INFO><INSTANCE_INFO><INSTANCE '
                + " ".join(f'{key}="{value}"' for key, value in instance.items())
                + "/></INSTANCE_INFO></INFO></VULN>" for qid in qids)
            + "<VULN><QID>104</QID><FLAGS>n</FLAGS></VULN></HOST>", encoding="utf-8")
        (directory / "result.json").write_text(json.dumps({
            "scanId": "scan", "vulnerabilities": [] if directory == candidate else [
                {"id": "102", "severity": 7.8, "cves": {"CVE-example": "link"}},
            ],
        }), encoding="utf-8")

    result = scan_qualys.compare(baseline, candidate, "baseline", "candidate", "2022")
    assert result["qids"] == [
        {"qid": "101", "status": "CLOSED"}, {"qid": "102", "status": "OPEN"},
        {"qid": "103", "status": "NEW"},
    ]
    for name, directory, expected in (
            ("baseline", baseline, {"101", "102"}), ("candidate", candidate, {"102", "103"})):
        normalized = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        assert normalized["scanId"] == "scan"
        findings = {entry["id"]: entry for entry in normalized["vulnerabilities"]}
        assert findings.keys() == result[name]["findings"].keys() == expected
        for qid, evidence in result[name]["findings"].items():
            assert evidence == {
                "resultRawString": "module evidence", "instances": [instance], "evidenceSource": "result.xml",
            }
            assert all(findings[qid][key] == value for key, value in evidence.items())
        if name == "baseline":
            assert findings["102"]["severity"] == 7.8
            assert findings["102"]["cves"] == {"CVE-example": "link"}
    assert scan_qualys.compare(baseline, candidate, "baseline", "candidate", "2022") == result
