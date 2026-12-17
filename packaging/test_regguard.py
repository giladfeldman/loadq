"""The install test's registry delete refuses anything but an exact test key (no PowerShell is run for bad paths)."""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("ti", sys.argv[1])
ti = importlib.util.module_from_spec(spec); spec.loader.exec_module(ti)
calls = []
ti.ps_cmd = lambda code, env: calls.append(code) or (0, "", "", 0)
bad = ["HKCU:\\Software\\", "HKCU:\\Software", "HKCU:\\Software\\loadq-setup-test-", "HKCU:\\Software\\loadq-setup-test-abc",
       "HKCU:\\Software\\loadq-setup-test-0a1b2c\\..", "HKCU:\\Software\\Microsoft", "", "HKCU:\\Software\\loadq-setup-test-0A1B2C"]
fails = 0
for p in bad:
    try:
        ti.remove_test_key(p, {})
        print("FAIL allowed", repr(p)); fails += 1
    except RuntimeError:
        print("ok   refused", repr(p))
if calls:
    print("FAIL PowerShell ran for a refused path"); fails += 1
ti.remove_test_key("HKCU:\\Software\\loadq-setup-test-0a1b2c", {})
ok = len(calls) == 1 and "-LiteralPath 'HKCU:\\Software\\loadq-setup-test-0a1b2c'" in calls[0]
print(("ok  " if ok else "FAIL"), "exact test key deleted by literal path")
fails += not ok
print("failures", fails)
sys.exit(1 if fails else 0)
