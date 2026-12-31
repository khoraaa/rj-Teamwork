from pathlib import Path


def test_ac1_case():
    root = Path(__file__).resolve().parents[1]
    m7 = root / "src" / "m7"
    view = m7 / "view.js"
    style = m7 / "style.css"
    assert view.is_file(), f"missing {view}"
    assert style.is_file(), f"missing {style}"
    js = view.read_text(encoding="utf-8")
    css = style.read_text(encoding="utf-8")
    assert js.strip(), "view.js is empty"
    assert css.strip(), "style.css is empty"
    assert "{" in css and "}" in css, "style.css has no rules"
    for text in ("找医生", "我的预约", "候补"):
        assert text in js, f"missing patient nav text: {text}"
    for text in ("我的排班", "我的病人"):
        assert text in js, f"missing doctor nav text: {text}"
    for text in ("排班管理", "预约总览", "统计审计"):
        assert text in js, f"missing admin nav text: {text}"
    assert "/api/waitlist" in js, "missing waitlist api binding"
    assert "/api/stats" in js, "missing stats api binding"
    assert "/api/audit-logs" in js, "missing audit-logs api binding"
    assert "/api/appointments" in js, "missing appointments api binding"
    assert "/api/schedules" in js, "missing schedules api binding"
    assert "complete" in js, "missing complete appointment binding"
    assert "cancel" in js, "missing cancel appointment binding"
    assert "fetch(" in js, "view.js must call real api via fetch"
    assert "session-" not in js, "view.js must not contain fake session tokens"
