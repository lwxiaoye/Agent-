from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_windows_scripts_use_project_virtual_environment_and_propagate_failures():
    for name in ("install.ps1", "index_knowledge.ps1", "start_local.ps1", "verify.ps1"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "$ErrorActionPreference = 'Stop'" in text
        assert "sk-" not in text
    assert ".venv\\Scripts\\python.exe" in (ROOT / "scripts" / "start_local.ps1").read_text(encoding="utf-8")


def test_runbook_and_checklist_contain_required_operations():
    runbook = (ROOT / "docs" / "LOCAL_PRODUCTION.md").read_text(encoding="utf-8")
    checklist = (ROOT / "docs" / "LAUNCH_CHECKLIST.md").read_text(encoding="utf-8")

    for phrase in ("docker compose up", "备份", "恢复", "轮换", "知识库"):
        assert phrase in runbook
    for phrase in ("测试", "安全", "持久化", "DeepSeek", "Chroma"):
        assert phrase in checklist
