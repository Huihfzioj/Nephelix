import json
import logging
import asyncio
import re
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, AuditReport

logger = logging.getLogger(__name__)

#TODO : FIX THIS
#TODO : Look into integrating codebadger's mcp server 
#TODO : Look into LLM x CPG 

class SourceSecurityScanAgent(BaseAgent):
    name = "source_security_scan"
    description = "Tiered security scan: Trivy+Semgrep always, Joern+Neo4j optional"
    required_state_keys = ["vcs_adapter"]

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        vcs_adapter = state.vcs_adapter
        if not vcs_adapter:
            raise ValueError("vcs_adapter is required")

        # Joern moved to separate CodeBadger integration (placeholder for now)
        # To enable deep scans in future, configure Joern as separate service
        enable_deep = False
        findings = []

        # ── Verify sandbox ────────────────────────────────────────────────────
        result = vcs_adapter.exec(["ls", "/repo"], timeout=10)
        if result.exit_code != 0:
            raise RuntimeError(f"Cannot access sandbox: {result.stderr}")

        # ── TIER 1: Always runs ───────────────────────────────────────────────
        logger.info("[scan] tier 1: trivy + semgrep")
        findings.extend(await self._run_trivy(vcs_adapter))
        findings.extend(await self._run_semgrep(vcs_adapter))

        # ── TIER 2: Deep scan (Joern) - PLACEHOLDER ───────────────────────────
        if enable_deep:
            logger.info("[scan] tier 2: joern deep analysis")
            findings.extend(await self._run_joern(vcs_adapter, state))

        critical = sum(1 for f in findings if f.get("severity") == "CRITICAL")
        high     = sum(1 for f in findings if f.get("severity") == "HIGH")
        logger.info("[scan] done: %d critical, %d high, %d total", critical, high, len(findings))

        return {
            "source_security_report": AuditReport(
                findings           = findings,
                compliance_passed  = (critical == 0),
                critical_count     = critical,
                high_count         = high,
                fixable_findings   = [],
                unfixable_findings = [],
                common_findings    = [],
                exhausted          = False,
            )
        }

    # ── Trivy ─────────────────────────────────────────────────────────────────

    async def _run_trivy(self, vcs_adapter) -> list[dict]:
        # Run trivy with SARIF output
        result = vcs_adapter.exec([
            "trivy", "fs", "/repo",
            "--format=sarif",
            "--severity=HIGH,CRITICAL",
            "--skip-db-update",
            "--output=/tmp/trivy.sarif"
        ], timeout=600)

        logger.info("[trivy] scan exit_code=%d", result.exit_code)

        # Use bash -c to execute jq with proper quoting
        parse_result = vcs_adapter.exec([
            "bash", "-c",
            """jq -r '.runs[].results[] | [.ruleId, .level, (.message.text // .message // ""), (.properties.package // ""), (.properties.version // "")] | @csv' /tmp/trivy.sarif"""
        ], timeout=60)

        if not parse_result.stdout or not parse_result.stdout.strip():
            logger.info("[trivy] no vulnerabilities found")
            return []

        findings = []
        try:
            import csv
            import io
            reader = csv.reader(io.StringIO(parse_result.stdout))
            for row in reader:
                if len(row) >= 5:
                    findings.append({
                        "tool":     "trivy",
                        "type":     "CVE",
                        "id":       row[0],
                        "severity": "CRITICAL" if row[1] == "error" else "HIGH",
                        "title":    row[2][:200] if row[2] else "",
                        "package":  row[3],
                        "version":  row[4],
                    })
            logger.info("[trivy] found %d vulnerabilities", len(findings))
            return findings
        except (IndexError, ValueError) as e:
            logger.error("[trivy] parse error: %s", e)
            return []


    # ── Semgrep ───────────────────────────────────────────────────────────────
    # Lightweight rulesets only — secrets + OWASP top 10
    # p/security-audit is too slow for always-on

    async def _run_semgrep(self, vcs_adapter) -> list[dict]:
        # Run semgrep and save to file
        result = vcs_adapter.exec([
            "semgrep", "scan",
            "--config=p/secrets",
            "--config=p/owasp-top-ten",
            "/repo",
            "--json",
            "--metrics=off",
            "--output=/tmp/semgrep.json"
        ], timeout=900)

        logger.info("[semgrep] scan exit_code=%d", result.exit_code)

        # Use bash -c to execute jq with proper quoting
        parse_result = vcs_adapter.exec([
            "bash", "-c",
            """jq -r '.results[] | [.check_id, (.extra.severity // "WARNING"), (.message // ""), (.path // ""), (.start.line // 0 | tostring)] | @csv' /tmp/semgrep.json"""
        ], timeout=60)

        if not parse_result.stdout or not parse_result.stdout.strip():
            logger.info("[semgrep] no issues found")
            return []

        findings = []
        try:
            import csv
            import io
            severity_map = {"ERROR": "CRITICAL", "WARNING": "HIGH", "NOTE": "MEDIUM", "INFO": "LOW"}
            reader = csv.reader(io.StringIO(parse_result.stdout))
            for row in reader:
                if len(row) >= 5:
                    findings.append({
                        "tool":        "semgrep",
                        "type":        "CODE_PATTERN",
                        "id":          row[0],
                        "severity":    severity_map.get(row[1], "MEDIUM"),
                        "title":       row[2][:200] if row[2] else "",
                        "description": row[2] if row[2] else "",
                        "file":        row[3],
                        "line":        int(row[4]) if row[4] and row[4].isdigit() else 0,
                    })
            logger.info("[semgrep] found %d issues", len(findings))
            return findings
        except (IndexError, ValueError) as e:
            logger.error("[semgrep] parse error: %s", e)
            return []

    def _map_semgrep_severity(self, s: str) -> str:
        return {"ERROR": "CRITICAL", "WARNING": "HIGH",
                "NOTE": "MEDIUM", "INFO": "LOW"}.get(s, "MEDIUM")

    # ── Joern - PLACEHOLDER ───────────────────────────────────────────────────
    # Joern deep analysis has been moved to separate CodeBadger integration.
    # This placeholder allows the pipeline to run with lightweight tools (Trivy+Semgrep)
    # while Joern is developed as a standalone service.

    async def _run_joern(self, vcs_adapter, state: PipelineState) -> list[dict]:
        """
        PLACEHOLDER: Joern deep CPG analysis moved to separate CodeBadger integration.
        Returns empty findings list for now.

        Joern will be integrated as a separate service in the future, allowing:
        - Code Property Graph (CPG) generation
        - Taint flow analysis
        - Neo4j graph database export

        This enables the core pipeline (Trivy + Semgrep) to run quickly without
        waiting for Joern's compilation and analysis (which can take 10+ minutes).
        """
        logger.info("[joern] PLACEHOLDER: Joern moved to separate CodeBadger integration")
        logger.info("[joern] Skipping deep CPG analysis - continue with Trivy+Semgrep results")
        logger.info("[joern] Note: Enable Joern integration when ready for production deep analysis")
        return []


# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# TEST MAIN
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────


async def main():
    """
    Test the SourceSecurityScanAgent with a real GitHub repository.
    
    Usage:
        python -m backend.orchestrator.agents.source_security_scan.agent
    
    This will:
    1. Clone a sample repository into an ACI sandbox
    2. Run Trivy vulnerability scan
    3. Run Semgrep pattern-based security scan
    4. (Optionally) Run Joern deep analysis
    5. Display all findings
    """
    
    # ── Setup logging ─────────────────────────────────────────────────────────
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s | %(name)s | %(levelname)s | %(message)s'
    )
    logger_main = logging.getLogger("test_main")
    
    try:
        # ── Import VCS adapter ────────────────────────────────────────────────
        from backend.vcs_adapter.github import GitHubAdapter
        from backend.shared.config import settings

        logger_main.info("════════════════════════════════════════════════════════════")
        logger_main.info("  SOURCE SECURITY SCAN AGENT TEST")
        logger_main.info("════════════════════════════════════════════════════════════")

        # ── Create VCS adapter and spawn sandbox ────────────────────────────────
        logger_main.info("[setup] Creating sandbox...")

        # Test with a public repository (Spring Boot sample)
        test_repo_url = "https://github.com/spring-projects/spring-boot"

        adapter = GitHubAdapter(token="")

        # Use the sandbox context manager to clone and setup
        async with adapter.sandbox(test_repo_url, token="") as vcs:
            logger_main.info("[setup] ✓ Sandbox created")
            logger_main.info("[setup] Repository: %s", test_repo_url)

            # ── Verify tools are present ──────────────────────────────────────────
            logger_main.info("[diag] Verifying tools in sandbox...")
            test_trivy = vcs.exec(["trivy", "--version"], timeout=10)
            logger_main.info("[diag] trivy exit_code=%d stdout=%s", test_trivy.exit_code, test_trivy.stdout[:100] if test_trivy.stdout else "(empty)")

            # Try to get container logs for debugging
            try:
                logs = vcs.get_logs()
                if logs:
                    logger_main.info("[diag] container logs:\n%s", logs[-1000:])  # last 1000 chars
            except Exception as e:
                logger_main.warning("[diag] could not get logs: %s", e)

            # ── Create pipeline state ─────────────────────────────────────────────
            from backend.shared.schemas.pipeline_state import PipelineConfig, PipelineState

            state = PipelineState(
                run_id="test-scan-001",
                user_id="test-user",
                repo_url=test_repo_url,
                vcs_adapter=vcs,
                config=PipelineConfig(
                    enable_transformation=False,
                    enable_migration=False,
                    enable_finops=False,
                    enable_qa=False,
                )
            )

            # ── Run agent ─────────────────────────────────────────────────────────
            logger_main.info("[scan] Starting security scans...")
            logger_main.info("[scan]   - Trivy: Vulnerability scanning")
            logger_main.info("[scan]   - Semgrep: Pattern-based security scanning")
            logger_main.info("[scan]   - Joern: PLACEHOLDER (moved to CodeBadger integration)")

            agent = SourceSecurityScanAgent()
            result = await agent._execute(state)

            # ── Display findings ──────────────────────────────────────────────────
            audit_report = result.get("source_security_report")

            logger_main.info("════════════════════════════════════════════════════════════")
            logger_main.info("  SCAN RESULTS")
            logger_main.info("════════════════════════════════════════════════════════════")

            if audit_report:
                print(f"\n📊 Summary:")
                print(f"   Total Findings:  {len(audit_report.findings)}")
                print(f"   Critical:        {audit_report.critical_count}")
                print(f"   High:            {audit_report.high_count}")
                print(f"   Compliance Pass: {audit_report.compliance_passed}")

                if audit_report.findings:
                    print(f"\n🔍 Top 10 Findings:\n")
                    for i, finding in enumerate(audit_report.findings[:10], 1):
                        severity_emoji = {
                            "CRITICAL": "🔴",
                            "HIGH": "🟠",
                            "MEDIUM": "🟡",
                            "LOW": "🟢",
                        }.get(finding.get("severity"), "⚪")

                        print(f"{i}. {severity_emoji} [{finding.get('tool', 'unknown').upper()}] "
                              f"{finding.get('severity', 'UNKNOWN')} - "
                              f"{finding.get('title', 'No title')[:80]}")

                        if finding.get("package"):
                            print(f"   Package: {finding['package']} @ {finding.get('version', 'unknown')}")
                        if finding.get("file"):
                            print(f"   File: {finding['file']}:{finding.get('line', '?')}")
                        if finding.get("id"):
                            print(f"   ID: {finding['id']}")
                        print()

            logger_main.info("════════════════════════════════════════════════════════════")
            logger_main.info("  TEST COMPLETE ✓")
            logger_main.info("════════════════════════════════════════════════════════════")

    except Exception as e:
        logger_main.error("❌ Test failed: %s", e, exc_info=True)
        # Print container logs for debugging
        try:
            logs = adapter.get_logs()
            if logs:
                logger_main.error("\n════════════════════════════════════════════════════════════")
                logger_main.error("  CONTAINER LOGS")
                logger_main.error("════════════════════════════════════════════════════════════")
                logger_main.error(logs)
        except:
            pass
        raise


if __name__ == "__main__":
    asyncio.run(main())