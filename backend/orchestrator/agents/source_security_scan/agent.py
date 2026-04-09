import json
import logging
import asyncio
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, AuditReport

logger = logging.getLogger(__name__)

#TODO : Test the working of the tools and parsing 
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

        enable_deep = state.config.enable_deep_security_scan
        findings = []

        # ── Verify sandbox ────────────────────────────────────────────────────
        result = vcs_adapter.exec(["ls", "/repo"], timeout=10)
        if result.exit_code != 0:
            raise RuntimeError(f"Cannot access sandbox: {result.stderr}")

        # ── TIER 1: Always runs ───────────────────────────────────────────────
        logger.info("[scan] tier 1: trivy + semgrep")
        findings.extend(await self._run_trivy(vcs_adapter))
        findings.extend(await self._run_semgrep(vcs_adapter))

        # ── TIER 2: Deep scan (Joern) ─────────────────────────────────────────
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
        result = vcs_adapter.exec([
            "trivy", "fs", "/repo",
            "--format", "json",
            "--severity", "HIGH,CRITICAL",
            "--quiet",
            "--skip-db-update",          # faster — no network call
            "-o", "/tmp/trivy.json",
        ], timeout=120)

        if result.exit_code != 0:
            logger.warning("[trivy] failed: %s", result.stderr[:200])
            return []

        read = vcs_adapter.exec(["cat", "/tmp/trivy.json"], timeout=15)
        if not read.stdout.strip():
            return []

        try:
            return self._parse_trivy(json.loads(read.stdout))
        except json.JSONDecodeError as e:
            logger.warning("[trivy] parse error: %s", e)
            return []

    def _parse_trivy(self, data: dict) -> list[dict]:
        findings = []
        for result in data.get("Results", []):
            for vuln in result.get("Vulnerabilities", []):
                findings.append({
                    "tool":     "trivy",
                    "type":     "CVE",
                    "id":       vuln.get("VulnerabilityID", ""),
                    "title":    vuln.get("Title", ""),
                    "severity": vuln.get("Severity", "UNKNOWN"),
                    "package":  vuln.get("PkgName", ""),
                    "version":  vuln.get("InstalledVersion", ""),
                    "target":   result.get("Target", ""),
                })
        logger.info("[trivy] %d findings", len(findings))
        return findings

    # ── Semgrep ───────────────────────────────────────────────────────────────
    # Lightweight rulesets only — secrets + OWASP top 10
    # p/security-audit is too slow for always-on

    async def _run_semgrep(self, vcs_adapter) -> list[dict]:
        result = vcs_adapter.exec([
            "semgrep", "scan",
            "--config=p/secrets",
            "--config=p/owasp-top-ten",
            "/repo",
            "--json-output=/tmp/semgrep.json",
            "--quiet", "--metrics=off", "--no-error",
        ], timeout=180)

        if result.exit_code != 0:
            logger.warning("[semgrep] failed: %s", result.stderr[:200])
            return []

        extract = vcs_adapter.exec([
            "python3", "-c",
            "import json; d=json.load(open('/tmp/semgrep.json')); "
            "r=d.get('results',[]); print(len(r)); "
            "[print(json.dumps(x)) for x in r[:200]]"
        ], timeout=20)

        if not extract.ok or not extract.stdout.strip():
            return []

        lines    = extract.stdout.strip().splitlines()
        findings = []
        for line in lines[1:]:
            try:
                r = json.loads(line)
                findings.append({
                    "tool":        "semgrep",
                    "type":        "CODE_PATTERN",
                    "id":          r.get("check_id", ""),
                    "title":       r.get("message", "")[:200],
                    "severity":    self._map_semgrep_severity(
                                       r.get("extra", {}).get("severity",
                                       r.get("severity", "WARNING"))),
                    "description": r.get("message", ""),
                    "file":        r.get("path", ""),
                    "line":        r.get("start", {}).get("line", 0),
                    "code":        r.get("extra", {}).get("lines", ""),
                })
            except json.JSONDecodeError:
                continue

        logger.info("[semgrep] %d findings", len(findings))
        return findings

    def _map_semgrep_severity(self, s: str) -> str:
        return {"ERROR": "CRITICAL", "WARNING": "HIGH",
                "NOTE": "MEDIUM", "INFO": "LOW"}.get(s, "MEDIUM")

    # ── Joern ─────────────────────────────────────────────────────────────────

    async def _run_joern(self, vcs_adapter, state: PipelineState) -> list[dict]:
        """
        1. Write a Scala script to /tmp/scan.sc
        2. Run joern --script /tmp/scan.sc  (blocking, long timeout)
        3. Parse /tmp/joern_findings.json
        4. Optionally export CPG to Neo4j
        """
        # Write the Joern script into the container
        script = self._build_joern_script()
        write = vcs_adapter.exec([
            "sh", "-c", f"cat > /tmp/scan.sc << 'ENDOFSCRIPT'\n{script}\nENDOFSCRIPT"
        ], timeout=15)

        if write.exit_code != 0:
            logger.warning("[joern] failed to write script: %s", write.stderr)
            return []

        # Run Joern — this is slow, give it 10 min
        logger.info("[joern] building CPG and running queries...")
        result = vcs_adapter.exec([
            "joern", "--script", "/tmp/scan.sc",
            "--param", "inputPath=/repo",
            "--param", "outputFile=/tmp/joern_findings.json",
        ], timeout=600)

        if result.exit_code != 0:
            logger.warning("[joern] failed: %s", result.stderr[:300])
            return []

        # Read findings
        read = vcs_adapter.exec([
            "python3", "-c",
            "import sys; sys.stdout.buffer.write(open('/tmp/joern_findings.json','rb').read())"
        ], timeout=20)

        if not read.stdout.strip():
            logger.info("[joern] no findings or empty output")
            return []

        try:
            raw_findings = json.loads(read.stdout)
        except json.JSONDecodeError as e:
            logger.warning("[joern] parse error: %s", e)
            return []

        findings = self._parse_joern_findings(raw_findings)
        logger.info("[joern] %d findings", len(findings))

        # ── Export CPG to Neo4j if configured ─────────────────────────────────
        neo4j_uri = getattr(state.config, "neo4j_uri", None)
        if neo4j_uri:
            await self._export_to_neo4j(vcs_adapter, state)

        return findings

    def _build_joern_script(self) -> str:
        """
        Joern Scala script that:
        1. Imports the repo as a CPG
        2. Runs built-in scan queries
        3. Runs custom taint-flow queries
        4. Writes findings to JSON
        """
        return r"""
import io.joern.joerncli.console.JoernWorkspaceLoader
import io.shiftleft.semanticcpg.language._
import io.joern.dataflowengineoss.language._
import io.joern.dataflowengineoss.queryengine.EngineContext
import scala.util.{Try, Success, Failure}
import ujson._

@main def exec(inputPath: String, outputFile: String) = {

  // ── 1. Import code ────────────────────────────────────────────────────────
  importCode(inputPath)

  // ── 2. Joern built-in scan ────────────────────────────────────────────────
  val scanResults = joerncli.scan.Scan.runScanners(cpg)

  // ── 3. Custom taint queries ───────────────────────────────────────────────
  implicit val context: EngineContext = EngineContext()

  // Dangerous function calls
  val dangerousCalls = cpg.call
    .name("strcpy|strcat|sprintf|gets|scanf|system|exec|popen")
    .map(c => Map(
      "type"     -> "DANGEROUS_CALL",
      "title"    -> s"Dangerous function: ${c.name}",
      "severity" -> "HIGH",
      "file"     -> c.location.filename,
      "line"     -> c.location.lineNumber.getOrElse(0).toString,
      "code"     -> c.code,
    )).l

  // Taint: user input → dangerous sink
  val sources = cpg.identifier
    .name("argv|input|request|user_input|stdin")

  val sinks = cpg.call
    .name("strcpy|system|exec|sprintf|printf")

  val taintFlows = Try {
    sinks.reachableByFlows(sources).map { flow =>
      val last = flow.elements.last
      Map(
        "type"     -> "TAINT_FLOW",
        "title"    -> s"Taint flow to ${last.code}",
        "severity" -> "CRITICAL",
        "file"     -> last.location.filename,
        "line"     -> last.location.lineNumber.getOrElse(0).toString,
        "code"     -> last.code,
      )
    }.l
  }.getOrElse(List.empty)

  // ── 4. Write output ───────────────────────────────────────────────────────
  val allFindings = dangerousCalls ++ taintFlows ++ scanResults.map(r => Map(
    "type"     -> "SCAN",
    "title"    -> r.name,
    "severity" -> (if (r.score >= 8) "CRITICAL" else if (r.score >= 5) "HIGH" else "MEDIUM"),
    "file"     -> r.filename,
    "line"     -> r.lineNumber.toString,
    "code"     -> "",
  ))

  val json = ujson.write(allFindings.map(f => ujson.Obj(
    f.map { case (k, v) => k -> ujson.Str(v.toString) }.toSeq: _*
  )))

  os.write.over(os.Path(outputFile), json)
  println(s"[joern] wrote ${allFindings.size} findings to $outputFile")
}
"""

    def _parse_joern_findings(self, raw: list) -> list[dict]:
        findings = []
        for item in raw:
            findings.append({
                "tool":     "joern",
                "type":     item.get("type", "UNKNOWN"),
                "id":       "",
                "title":    item.get("title", ""),
                "severity": item.get("severity", "MEDIUM"),
                "file":     item.get("file", ""),
                "line":     int(item.get("line", 0) or 0),
                "code":     item.get("code", ""),
            })
        return findings

    # ── Neo4j export ──────────────────────────────────────────────────────────

    async def _export_to_neo4j(self, vcs_adapter, state: PipelineState):
        """
        Export the CPG to Neo4j using a Python script running inside the sandbox.
        The sandbox has neo4j Python driver installed.
        """
        neo4j_uri      = state.config.neo4j_uri
        neo4j_user     = getattr(state.config, "neo4j_user", "neo4j")
        neo4j_password = getattr(state.config, "neo4j_password", "")
        run_id         = state.run_id

        export_script = f"""
import json
from neo4j import GraphDatabase

findings = json.load(open('/tmp/joern_findings.json'))

driver = GraphDatabase.driver(
    "{neo4j_uri}",
    auth=("{neo4j_user}", "{neo4j_password}")
)

with driver.session() as session:
    # Create scan node
    session.run(
        "MERGE (s:Scan {{run_id: $run_id}}) SET s.timestamp = timestamp()",
        run_id="{run_id}"
    )
    # Create finding nodes and link to scan
    for f in findings:
        session.run('''
            MATCH (s:Scan {{run_id: $run_id}})
            CREATE (f:Finding {{
                type: $type,
                title: $title,
                severity: $severity,
                file: $file,
                line: $line,
                tool: "joern"
            }})
            CREATE (s)-[:HAS_FINDING]->(f)
        ''', run_id="{run_id}", **f)

driver.close()
print(f"Exported {{len(findings)}} findings to Neo4j")
"""

        write = vcs_adapter.exec([
            "sh", "-c",
            f"cat > /tmp/neo4j_export.py << 'EOF'\n{export_script}\nEOF"
        ], timeout=15)

        if write.exit_code != 0:
            logger.warning("[neo4j] failed to write export script")
            return

        run = vcs_adapter.exec(["python3", "/tmp/neo4j_export.py"], timeout=60)
        if run.exit_code != 0:
            logger.warning("[neo4j] export failed: %s", run.stderr[:200])
        else:
            logger.info("[neo4j] %s", run.stdout.strip())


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
        
        # ── Create VCS adapter (clone repo into sandbox) ────────────────────
        logger_main.info("[setup] Creating sandbox...")
        
        # Test with a public repository (Spring Boot sample)
        test_repo_url = "https://github.com/spring-projects/spring-boot"
        test_repo_auth_url = test_repo_url  # Public repo, no auth needed
        
        adapter = GitHubAdapter(
            repo_url=test_repo_url,
            branch="main"
        )
        
        logger_main.info("[setup] ✓ Sandbox created")
        logger_main.info("[setup] Repository: %s", test_repo_url)
        
        # ── Create pipeline state ─────────────────────────────────────────────
        from backend.shared.schemas.pipeline_state import PipelineConfig
        
        state = PipelineState(
            run_id="test-scan-001",
            user_id="test-user",
            repo_url=test_repo_url,
            vcs_adapter=adapter,
            config=PipelineConfig(
                enable_deep_security_scan=False,  # Set to True for Joern (slower, needs compilation)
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
        logger_main.info("[scan]   - Joern: %s", "ENABLED" if state.config.enable_deep_security_scan else "DISABLED")
        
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
        raise
    
    finally:
        # ── Cleanup ───────────────────────────────────────────────────────────
        try:
            if 'adapter' in locals():
                logger_main.info("[cleanup] Destroying sandbox...")
                adapter.destroy(timeout=30)
                logger_main.info("[cleanup] ✓ Sandbox destroyed")
        except Exception as cleanup_err:
            logger_main.warning("[cleanup] Error during cleanup: %s", cleanup_err)


if __name__ == "__main__":
    asyncio.run(main())