import io, re
for f in ("tools/acceptance_runner.py","test_unit.py","tools/smoke_test.py"):
    t = io.open(f, encoding="utf-8", errors="replace").read()
    doc = (t.split('"""')[1] if '"""' in t else "")[:700]
    print("### %s (%d lines)" % (f, len(t.splitlines())))
    print(doc.strip()[:600])
    mains = re.findall(r"^def (main|test_\w+)", t, re.M)
    print("   defs:", len(mains))
    print()
