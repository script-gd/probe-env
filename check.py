import sys
from pathlib import Path
from xml.etree import ElementTree as ET

stage = sys.argv[1]
results = {}
for file in Path("build/test-results/test").glob("TEST-*.xml"):
    suite = ET.parse(file).getroot()
    name = suite.get("name").split(".")[-1]
    cases = suite.findall("testcase")
    results[name] = cases
    print(stage, name, *(f"{k}={suite.get(k)}" for k in ["tests", "failures", "errors", "skipped", "time"]))
    for case in cases:
        for result in case:
            print(case.get("name"), result.tag, result.get("message", "")[:300])
    assert suite.get("errors") == "0"

lookup = next(c for c in results["EditorAddonScriptLanguageEngineTest"]
              if c.get("name").startswith("lspLookupProxiesHoverAndDefinition"))
failures = [c for suite in results.values() for c in suite if c.find("failure") is not None]
skips = [c for suite in results.values() for c in suite if c.find("skipped") is not None]
if stage == "broken":
    assert "Godot version probe timed out" in lookup.find("failure").get("message")
    assert sum(c in failures for c in results["FrontendClassHeaderDiscoveryTest"]) == 4
    assert len(failures) == 5 and not skips
else:
    assert not failures
    assert skips == ([] if stage == "fixed48" else [lookup])
    if stage == "fixed451":
        assert len(results["FrontendClassHeaderDiscoveryTest"]) == 19
        assert len(results["CallGlobalInsnGenEngineTest"]) == 1
        assert len(results["EditorAddonScriptLanguageEngineTest"]) == 2
print(stage, "verified")
