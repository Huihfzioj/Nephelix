import base64
import gzip
import json
import logging
import asyncio
import re
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState
from backend.shared.finding_classifier import build_audit_report
from backend.orchestrator.agents.finding_fixer import propose_fixes

logger = logging.getLogger(__name__)

# TODO: Look into integrating codebadger's mcp server.
# TODO: Look into LLM x CPG.

# ANSI / control-sequence stripper for PTY-polluted exec stdout.
_ANSI_RE = re.compile(
    r'\x1b(?:'
    r'\[[\x20-\x3f]*[\x40-\x7e]'
    r'|[\x20-\x2f]+[\x40-\x7e]'
    r'|\][^\x07\x1b]*(?:\x07|\x1b\\)'
    r'|[P\^_X][^\x1b]*\x1b\\'
    r'|[@-~]'
    r')'
)


class SourceSecurityScanAgent(BaseAgent):
    name = "source_security_scan"
    description = "Runs source security scans (Trivy, Semgrep, optional Joern)."

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        # The sandbox handle lives in the process-local registry (NOT in the
        # checkpointed state — it isn't serialisable). setup_sandbox stashed it
        # keyed by run_id.
        from backend.shared.sandbox_registry import get_sandbox
        vcs_adapter = get_sandbox(state.run_id)
        if not vcs_adapter:
            raise ValueError("sandbox adapter not found for this run")

        # Joern deep analysis is disabled (it was previously gated by the now
        # removed `policy_profile == "strict"`). Re-enable via a dedicated flag
        # if deep scanning is reintroduced.
        enable_deep = False
        findings: list[dict] = []
        # Soft scanner failures surface here.  See AuditReport.scanner_warnings
        # for the rationale — we don't want "trivy DB couldn't download"
        # to look identical to "repo is clean" on the dashboard.
        scanner_warnings: list[str] = []

        # ── Verify sandbox ────────────────────────────────────────────────────
        result = vcs_adapter.exec(["ls", "/repo"], timeout=10)
        if result.exit_code != 0:
            raise RuntimeError(f"Cannot access sandbox: {result.stderr}")

        # ── TIER 1: Always runs ───────────────────────────────────────────────
        logger.info("[scan] tier 1: trivy + semgrep")
        _trivy_findings, _trivy_warnings = await self._run_trivy(vcs_adapter)
        findings.extend(_trivy_findings)
        scanner_warnings.extend(_trivy_warnings)

        _semgrep_findings, _semgrep_warnings = await self._run_semgrep(vcs_adapter)
        findings.extend(_semgrep_findings)
        scanner_warnings.extend(_semgrep_warnings)

        # ── TIER 2: Deep scan (Joern) ─────────────────────────────────────────
        if enable_deep:
            logger.info("[scan] tier 2: joern deep analysis (if available)")
            findings.extend(await self._run_joern(vcs_adapter))

        # Categorize + build the report through the SHARED classifier so the
        # source scan and the security_compliance agent agree on what
        # "fixable" means and on the compliance gate.
        report = build_audit_report(findings)
        report.scanner_warnings = scanner_warnings

        # Enrich fixable code-change findings with a Groq-proposed fix
        # (before/after/reasoning) for the frontend to display. Enrichment
        # only — no-ops without a Groq key; never changes the verdict.
        await propose_fixes(report.findings)

        logger.info(
            "[scan] done: %d critical, %d high, %d fixable, %d unfixable, "
            "%d total (compliance_passed=%s, scanner_warnings=%d)",
            report.critical_count, report.high_count,
            len(report.fixable_findings), len(report.unfixable_findings),
            len(report.findings), report.compliance_passed,
            len(scanner_warnings),
        )

        return {"source_security_report": report}

    # ── Baked-script transport ─────────────────────────────────────────────────
    #
    # Trivy and Semgrep run via scripts pre-installed in the sandbox image at
    # /opt/helex/scripts/ — the same mechanism code_intelligence uses for
    # svc_parse / syft_filter / scip_index.  The host passes config as a single
    # URL-safe-b64 argv token and reads back a gzip+b64 framed result.
    #
    # The previous design inline-wrote runner + parser scripts via
    # `python3 -c "open(...).write(b64decode(b'<STD-B64>'))"`.  ACI joins argv
    # with spaces and runs it through /bin/sh -c, so the `+` chars in standard
    # base64 were URL-decoded to spaces, corrupting the script; the scan then
    # crashed or emitted truncated JSON and silently returned no findings.

    @staticmethod
    def _strip_ansi(raw: str) -> str:
        """Strip ANSI escapes + non-printable control bytes; keep newlines."""
        cleaned = _ANSI_RE.sub("", raw or "")
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', cleaned)

    def _decode_framed(self, raw_stdout: str, label: str) -> dict | None:
        """Decode a ||GZ:<gzip+b64>|| (or ||<b64>||) framed payload.

        A crashed sandbox script emits a PARTIAL main frame followed by the
        crash-recovery frame, so a single non-greedy `||GZ:(.*?)||` match would
        grab the truncated first one.  Decode EVERY frame and keep the last that
        yields valid JSON — identical to svc_parse / dep_collect on the
        code_intelligence side.
        """
        cleaned = self._strip_ansi(raw_stdout)
        starts = [m.start() for m in re.finditer(r"\|\|(?:GZ:)?", cleaned)]
        doc: dict | None = None
        for i, s in enumerate(starts):
            seg = cleaned[s:(starts[i + 1] if i + 1 < len(starts) else len(cleaned))]
            is_gz = seg.startswith("||GZ:")
            body = seg[5:] if is_gz else seg[2:]
            body = re.sub(r"[^A-Za-z0-9+/]", "", body)
            if not body:
                continue
            body += "=" * ((4 - len(body) % 4) % 4)
            try:
                dec = base64.b64decode(body)
                if is_gz:
                    dec = gzip.decompress(dec)
                cand = json.loads(dec.decode("utf-8", errors="replace"))
                if isinstance(cand, dict):
                    doc = cand  # last valid wins
            except Exception:
                continue
        if doc is None and starts:
            logger.warning(
                "[scan] %s: found %d frame marker(s) but none decoded",
                label, len(starts),
            )
        return doc

    async def _run_baked_script(
        self,
        vcs_adapter,
        script: str,
        cfg: dict,
        timeout: int,
        label: str,
    ) -> dict | None:
        """Invoke /opt/helex/scripts/<script> with a URL-safe-b64 argv token
        and decode its framed stdout.

        Returns the parsed dict, or None when the script is missing from the
        image or produced no decodable frame.
        """
        loop = asyncio.get_running_loop()
        cfg_b64 = base64.urlsafe_b64encode(json.dumps(cfg).encode()).decode()
        result = await loop.run_in_executor(
            None,
            lambda: vcs_adapter.exec(
                ["python3", f"/opt/helex/scripts/{script}", cfg_b64],
                timeout=timeout,
            ),
        )
        raw = result.stdout or ""
        logger.info(
            "[scan] %s exec: exit=%s stdout_len=%d has_frame=%s stderr_sample=%r",
            label,
            result.exit_code,
            len(raw),
            ("||" in raw),
            (result.stderr or "")[:200],
        )
        doc = self._decode_framed(raw, label)
        if doc is None:
            logger.warning(
                "[scan] %s: no framed output — the script may be missing from "
                "the sandbox image (rebuild Dockerfile.sandbox) or the tool "
                "exceeded its timeout",
                label,
            )
        return doc

    # ── Trivy ─────────────────────────────────────────────────────────────────

    async def _run_trivy(self, vcs_adapter) -> tuple[list[dict], list[str]]:
        """Run trivy in the sandbox.  Returns (findings, scanner_warnings).

        The vuln + java DBs are baked into the sandbox image so we no
        longer rely on a runtime download.  Any non-fatal scanner trouble
        (DB missing, no output, malformed JSON) is surfaced via the
        second tuple element and the agent's caller folds it into the
        AuditReport so dashboards can render an "incomplete scan" banner
        instead of misleading "0 findings."
        """
        warnings: list[str] = []
        # Same transport as svc_parse / semgrep / scip_index: invoke the
        # baked script with a single URL-safe-b64 argv token and decode
        # the inline ||GZ:|| gzip+b64 frame from stdout.  This is the
        # proven shape — `python3 /opt/helex/scripts/trivy_scan.py
        # <urlsafe-b64>` is exactly 3 whitespace-clean tokens, so ACI's
        # exec tokeniser doesn't shred it, and the b64 alphabet token
        # avoids the `+` ACI strips in transit.  Payload size is kept
        # under the WS reliability threshold by capping finding count
        # and message length inside trivy_scan.py.
        doc = await self._run_baked_script(
            vcs_adapter,
            script="trivy_scan.py",
            cfg={"severity": "HIGH,CRITICAL"},
            timeout=240,
            label="trivy",
        )
        if not doc:
            msg = "trivy: no payload returned from sandbox (script killed or transport broke)"
            logger.error("[trivy] %s", msg)
            warnings.append(msg)
            return [], warnings

        if doc.get("fatal_error"):
            tb_tail = str(doc["fatal_error"])[:1500]
            logger.error("[trivy] sandbox script crashed:\n%s", tb_tail)
            warnings.append(
                "trivy: sandbox script crashed — findings list is empty. "
                "Check API logs for the full traceback."
            )
            return [], warnings

        if doc.get("error"):
            err = str(doc["error"])[:500]
            # Promoted from WARNING → ERROR: this is a real failure, not
            # an "fyi" log.  Without it Step 2 silently shows 0 findings.
            logger.error("[trivy] scanner error: %s", err)
            warnings.append(f"trivy: {err}")

        diag = doc.get("diagnostics") or {}
        if diag:
            logger.info(
                "[trivy] diagnostics: exit=%s duration_s=%s targets=%s "
                "severity=%s returned=%s truncated=%s",
                diag.get("exit"), diag.get("duration_s"),
                diag.get("target_count"),
                diag.get("severity_breakdown"),
                diag.get("findings_returned"),
                diag.get("findings_truncated"),
            )
            if diag.get("findings_truncated"):
                warnings.append(
                    f"trivy: {diag['findings_truncated']} lower-severity "
                    "finding(s) omitted to keep the sandbox transport payload "
                    "under its size limit (critical/high are always kept)."
                )
            if diag.get("stderr_tail"):
                logger.info("[trivy] stderr tail: %s",
                            str(diag["stderr_tail"])[:500])

        findings = doc.get("findings") or []
        logger.info("[trivy] %d findings", len(findings))
        return findings, warnings

    # ── Semgrep ───────────────────────────────────────────────────────────────
    # Broad, multi-language security coverage. semgrep only applies the rules
    # that match the languages actually present in the repo, so these packs
    # generalize across any codebase:
    #   p/secrets         — hardcoded credentials / keys / tokens
    #   p/security-audit  — general security audit (the comprehensive pack)
    #   p/owasp-top-ten   — OWASP Top 10
    #   p/cwe-top-25      — CWE Top 25 most dangerous weaknesses

    async def _run_semgrep(self, vcs_adapter) -> tuple[list[dict], list[str]]:
        """Run semgrep in the sandbox.  Returns (findings, scanner_warnings).

        Same shape as `_run_trivy` — soft failures (rule-load errors,
        zero scanned files, errored exit) become warnings the caller
        surfaces on the AuditReport for dashboards to render."""
        warnings: list[str] = []
        doc = await self._run_baked_script(
            vcs_adapter,
            script="semgrep_scan.py",
            cfg={
                "configs": [
                    "p/secrets",
                    "p/security-audit",
                    "p/owasp-top-ten",
                    "p/cwe-top-25",
                ],
                "cap": 300,
            },
            timeout=420,
            label="semgrep",
        )
        if not doc:
            msg = "semgrep: no payload returned from sandbox"
            logger.error("[semgrep] %s", msg)
            warnings.append(msg)
            return [], warnings
        if doc.get("fatal_error"):
            tb_tail = str(doc["fatal_error"])[:1500]
            logger.error("[semgrep] sandbox script crashed:\n%s", tb_tail)
            warnings.append("semgrep: sandbox script crashed — findings list is empty.")
            return [], warnings
        if doc.get("error"):
            err = str(doc["error"])[:500]
            logger.error("[semgrep] scanner error: %s", err)
            warnings.append(f"semgrep: {err}")

        # Diagnostics — distinguish "genuinely 0 findings" from "semgrep
        # scanned nothing / failed to load its rulesets".
        diag = doc.get("diagnostics") or {}
        if diag:
            logger.info(
                "[semgrep] diagnostics: version=%s returncode=%s "
                "scanned_files=%s results=%s parse_errors=%s rule_errors=%d",
                diag.get("semgrep_version"), diag.get("returncode"),
                diag.get("scanned_files"), diag.get("result_count"),
                diag.get("parse_errors"), len(diag.get("rule_errors") or []),
            )
            # parse_errors = individual files semgrep couldn't parse (e.g.
            # template HTML) — benign, those files are simply skipped.
            if diag.get("parse_errors"):
                logger.info(
                    "[semgrep] %s file(s) skipped — unparseable for their "
                    "detected language (benign)", diag["parse_errors"],
                )
            # rule_errors = rulesets that failed to load — those rules
            # genuinely did not run.  This is a SCAN-INCOMPLETE signal.
            if diag.get("rule_errors"):
                err_list = diag["rule_errors"]
                logger.error(
                    "[semgrep] ruleset load errors (those rules did not run): %s",
                    err_list,
                )
                warnings.append(
                    f"semgrep: {len(err_list)} ruleset(s) failed to load — "
                    "rules in those packs did NOT run for this scan."
                )
            if diag.get("scanned_files") == 0:
                msg = (
                    "semgrep scanned 0 files — no source code was analysed. "
                    "Either the clone is empty or every file was unsupported."
                )
                logger.error("[semgrep] %s", msg)
                warnings.append(f"semgrep: {msg}")
            stderr_tail = (diag.get("stderr_tail") or "").strip()
            if stderr_tail and not (doc.get("findings")):
                logger.info("[semgrep] stderr tail: %s", stderr_tail[-400:])

        findings = doc.get("findings") or []
        logger.info("[semgrep] %d findings", len(findings))
        return findings, warnings

    # ── Joern ─────────────────────────────────────────────────────────────────

    async def _run_joern(self, vcs_adapter) -> list[dict]:
        """
        1. Write a Scala script to /tmp/scan.sc
        2. Run joern --script /tmp/scan.sc  (blocking, long timeout)
        3. Parse /tmp/joern_findings.json
        4. Parse and return findings
        """
        # Skip if joern is not available in the sandbox image
        check = vcs_adapter.exec(["sh", "-c", "command -v joern"], timeout=10)
        if check.exit_code != 0:
            logger.info("[joern] not available in sandbox image; skipping deep analysis")
            return []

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
        # Canonical finding schema — see backend/shared/finding_classifier.py.
        findings = []
        for item in raw:
            findings.append({
                "tool":          "joern",
                "type":          item.get("type", "UNKNOWN"),
                "rule_id":       "",
                "severity":      item.get("severity", "MEDIUM"),
                "title":         item.get("title", ""),
                "message":       item.get("title", ""),
                "file":          item.get("file", ""),
                "line":          int(item.get("line", 0) or 0),
                "resource":      "",
                "version":       "",
                "fixed_version": "",
                "code":          item.get("code", ""),
            })
        return findings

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

        adapter = GitHubAdapter(settings.GITHUB_TOKEN)
        logger_main.info("[setup] Repository: %s", test_repo_url)

        from backend.shared.schemas.pipeline_state import PipelineConfig

        async with adapter.sandbox(test_repo_url, settings.GITHUB_TOKEN) as _:
            logger_main.info("[setup] ✓ Sandbox created")

            from backend.shared.sandbox_registry import set_sandbox
            set_sandbox("test-scan-001", adapter)
            state = PipelineState(
                run_id="test-scan-001",
                user_id="test-user",
                repo_url=test_repo_url,
                config=PipelineConfig(
                    enable_finops=False,
                )
            )

            logger_main.info("[scan] Starting security scans...")
            logger_main.info("[scan]   - Trivy: Vulnerability scanning")
            logger_main.info("[scan]   - Semgrep: Pattern-based security scanning")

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

                    if finding.get("resource"):
                        print(f"   Package: {finding['resource']} @ {finding.get('version', 'unknown')}")
                    if finding.get("file"):
                        print(f"   File: {finding['file']}:{finding.get('line', '?')}")
                    if finding.get("rule_id"):
                        print(f"   Rule: {finding['rule_id']}")
                    fixability = "fixable" if finding.get("fixable") else "unfixable"
                    print(f"   Classification: {fixability} ({finding.get('fix_type', '?')})")
                    print()

        logger_main.info("════════════════════════════════════════════════════════════")
        logger_main.info("  TEST COMPLETE ✓")
        logger_main.info("════════════════════════════════════════════════════════════")

    except Exception as e:
        logger_main.error("❌ Test failed: %s", e, exc_info=True)
        raise

    finally:
        pass


if __name__ == "__main__":
    asyncio.run(main())
