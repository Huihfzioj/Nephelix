import base64
import json
import logging
import asyncio
import re
import time
from pathlib import Path
from typing import Any
from backend.orchestrator.agents.base import BaseAgent
from backend.shared.schemas.pipeline_state import PipelineState, AuditReport

logger = logging.getLogger(__name__)

# TODO: Look into integrating codebadger's mcp server.
# TODO: Look into LLM x CPG.


class SourceSecurityScanAgent(BaseAgent):
    name = "source_security_scan"
    description = "Runs source security scans (Trivy, Semgrep, optional Joern)."

    required_state_keys = ["vcs_adapter"]

    async def _execute(self, state: PipelineState) -> dict[str, Any]:
        vcs_adapter = state.vcs_adapter
        if not vcs_adapter:
            raise ValueError("vcs_adapter is required")

        enable_deep = (state.config.policy_profile or "standard") == "strict"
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
            logger.info("[scan] tier 2: joern deep analysis (if available)")
            findings.extend(await self._run_joern(vcs_adapter))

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
        output_path = "/tmp/trivy.json"
        result = self._run_tool_to_file(
            vcs_adapter,
            label="trivy",
            cmd=[
                "trivy", "fs", "/repo",
                "--format", "json",
                "--severity", "HIGH,CRITICAL",
                "--quiet",
                "-o", output_path,
            ],
            timeout=120,
            env={
                "TRIVY_DISABLE_VEX_NOTICE": "1",
                "TRIVY_SKIP_UPDATE": "true",
            },
        )

        first_run_msg = "cannot be specified on the first run"
        if first_run_msg in (result.stderr or "") or first_run_msg in (result.stdout or ""):
            result = self._run_tool_to_file(
                vcs_adapter,
                label="trivy",
                cmd=[
                    "trivy", "fs", "/repo",
                    "--format", "json",
                    "--severity", "HIGH,CRITICAL",
                    "--quiet",
                    "-o", output_path,
                ],
                timeout=180,
                env={
                    "TRIVY_DISABLE_VEX_NOTICE": "1",
                },
            )

        if result.exit_code != 0:
            logger.warning("[trivy] failed: %s", result.stderr[:200])
            return []

        findings = self._parse_trivy_in_sandbox(vcs_adapter, output_path)
        if findings is None:
            return []
        return findings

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
        output_path = "/tmp/semgrep.json"
        result = self._run_tool_to_file(
            vcs_adapter,
            label="semgrep",
            cmd=[
                "semgrep", "scan",
                "--config=p/secrets",
                "--config=p/owasp-top-ten",
                "/repo",
                "--json",
                "--output", output_path,
                "--quiet",
                "--metrics=off",
                "--no-error",
            ],
            timeout=180,
            env={
                "SEMGREP_SEND_METRICS": "off",
                "SEMGREP_ENABLE_VERSION_CHECK": "0",
                "SEMGREP_FORCE_COLOR": "0",
                "SEMGREP_CI": "1",
            },
        )

        if result.exit_code != 0:
            logger.warning("[semgrep] failed: %s", result.stderr[:200])
            return []

        findings = self._parse_semgrep_in_sandbox(vcs_adapter, output_path)
        if findings is None:
            return []

        logger.info("[semgrep] %d findings", len(findings))
        return findings

    def _map_semgrep_severity(self, s: str) -> str:
        return {"ERROR": "CRITICAL", "WARNING": "HIGH",
                "NOTE": "MEDIUM", "INFO": "LOW"}.get(s, "MEDIUM")

    # ── Sandbox JSON read helpers ───────────────────────────────────────────-

    def _run_json_tool(
        self,
        vcs_adapter,
        label: str,
        cmd: list[str],
        timeout: int,
        env: dict | None = None,
        output_mode: str = "sentinel",
    ):
        env = env or {}
        if output_mode == "chunked":
            script = (
                "import os,subprocess,base64,sys; "
                f"cmd={cmd!r}; "
                "env=os.environ.copy(); env.update({})".format(repr(env)) + "; "
                "p=subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env); "
                "sys.stderr.write(p.stderr[:1000].decode('utf-8','ignore')); "
                "b=base64.b64encode(p.stdout).decode(); "
                "chunk=2000; "
                "n=(len(b)+chunk-1)//chunk; "
                "[sys.stdout.write(f'B64|{i}|'+b[i*chunk:(i+1)*chunk]+'\\n') for i in range(n)]"
            )
        else:
            script = (
                "import os,subprocess,base64,sys; "
                f"cmd={cmd!r}; "
                "env=os.environ.copy(); env.update({})".format(repr(env)) + "; "
                "p=subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env); "
                "sys.stderr.write(p.stderr[:1000].decode('utf-8','ignore')); "
                "zb=__import__('zlib').compress(p.stdout, 9); "
                "b=base64.b64encode(zb).decode(); "
                "sys.stdout.write('||Z|'+str(len(b))+'|'+b+'||')"
            )
        script_b64 = base64.b64encode(script.encode()).decode()
        write_expr = (
            f"open('/tmp/{label}_json.py','wb')"
            f".write(__import__('base64').b64decode(b'{script_b64}'))"
        )
        vcs_adapter.exec(["python3", "-c", write_expr], timeout=20)
        result = vcs_adapter.exec(["python3", f"/tmp/{label}_json.py"], timeout=timeout)
        logger.info(
            "[scan] %s exec: exit=%s stdout_len=%d stderr_len=%d stderr_sample=%r",
            label,
            result.exit_code,
            len(result.stdout or ""),
            len(result.stderr or ""),
            (result.stderr or "")[:200],
        )
        return result

    def _run_tool_to_file(
        self,
        vcs_adapter,
        label: str,
        cmd: list[str],
        timeout: int,
        env: dict | None = None,
    ):
        env = env or {}
        script = (
            "import os,subprocess,sys; "
            f"cmd={cmd!r}; "
            "env=os.environ.copy(); env.update({})".format(repr(env)) + "; "
            "p=subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env); "
            "sys.stderr.write(p.stderr[:1000].decode('utf-8','ignore'))"
        )
        script_b64 = base64.b64encode(script.encode()).decode()
        write_expr = (
            f"open('/tmp/{label}_run.py','wb')"
            f".write(__import__('base64').b64decode(b'{script_b64}'))"
        )
        vcs_adapter.exec(["python3", "-c", write_expr], timeout=20)
        result = vcs_adapter.exec(["python3", f"/tmp/{label}_run.py"], timeout=timeout)
        logger.info(
            "[scan] %s exec: exit=%s stdout_len=%d stderr_len=%d stderr_sample=%r",
            label,
            result.exit_code,
            len(result.stdout or ""),
            len(result.stderr or ""),
            (result.stderr or "")[:200],
        )
        return result

    def _clean_pty(self, raw: str) -> str:
        ansi_re = re.compile(
            r'\x1b(?:'
            r'\[[\x20-\x3f]*[\x40-\x7e]'
            r'|[\x20-\x2f]+[\x40-\x7e]'
            r'|\][^\x07\x1b]*(?:\x07|\x1b\\)'
            r'|[P\^_X][^\x1b]*\x1b\\'
            r'|[@-~]'
            r')'
        )
        cleaned = ansi_re.sub("", raw)
        return re.sub(r'[\x00-\x1f\x7f�]', '', cleaned).strip()

    def _extract_b64(self, raw: str) -> tuple[str, bool]:
        matches = list(re.finditer(r'\|\|B64\|(\d+)\|(.*?)\|\|', raw, re.DOTALL))
        if matches:
            match = matches[-1]
            expected_len = int(match.group(1))
            data = re.sub(r'[^A-Za-z0-9+/]', '', match.group(2))
            if 0 < expected_len <= len(data) and expected_len % 4 != 1:
                data = data[:expected_len]
            if len(data) % 4 == 1:
                data = data[:-1]
            return data + '=' * ((4 - len(data) % 4) % 4), False

        matches = list(re.finditer(r'\|\|Z\|(\d+)\|(.*?)\|\|', raw, re.DOTALL))
        if matches:
            match = matches[-1]
            expected_len = int(match.group(1))
            data = re.sub(r'[^A-Za-z0-9+/]', '', match.group(2))
            if 0 < expected_len <= len(data) and expected_len % 4 != 1:
                data = data[:expected_len]
            if len(data) % 4 == 1:
                data = data[:-1]
            return data + '=' * ((4 - len(data) % 4) % 4), True

        matches = list(re.finditer(r'\|\|(\d+)\|(.*?)\|\|', raw, re.DOTALL))
        if matches:
            match = matches[-1]
            expected_len = int(match.group(1))
            data = re.sub(r'[^A-Za-z0-9+/]', '', match.group(2))
            if 0 < expected_len <= len(data) and expected_len % 4 != 1:
                data = data[:expected_len]
            if len(data) % 4 == 1:
                data = data[:-1]
            return data + '=' * ((4 - len(data) % 4) % 4), False

        fallback = re.search(r'\|\|(.*?)\|\|', raw, re.DOTALL)
        if not fallback:
            return "", False
        data = re.sub(r'[^A-Za-z0-9+/]', '', fallback.group(1))
        if len(data) % 4 == 1:
            data = data[:-1]
        return data + '=' * ((4 - len(data) % 4) % 4), False

    def _decode_b64_json(self, raw_out: str, label: str) -> dict | None:
        cleaned = self._clean_pty(raw_out)
        b64_payload, is_compressed = self._extract_b64(raw_out)
        if not b64_payload:
            b64_payload, is_compressed = self._extract_b64(cleaned)
        if not b64_payload:
            logger.warning(
                "[scan] %s stdout missing b64 sentinel: raw_len=%d cleaned_len=%d sample=%r",
                label,
                len(raw_out or ""),
                len(cleaned or ""),
                (cleaned or ""),
            )
            return None
        try:
            decoded = base64.b64decode(b64_payload)
        except Exception as exc:
            logger.warning("[scan] base64 decode error for %s: %s", label, exc)
            return None

        if is_compressed:
            try:
                decoded = __import__("zlib").decompress(decoded)
            except Exception as exc:
                logger.warning("[scan] zlib decode error for %s: %s", label, exc)
                is_compressed = False

        try:
            return json.loads(decoded.decode("utf-8"))
        except UnicodeDecodeError:
            try:
                return json.loads(decoded.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError as exc:
                logger.warning(
                    "[scan] json parse error for %s: %s (cleaned_sample=%r)",
                    label,
                    exc,
                    (cleaned or "")[:240],
                )
                return None
        except json.JSONDecodeError as exc:
            logger.warning(
                "[scan] json parse error for %s: %s (cleaned_sample=%r)",
                label,
                exc,
                (cleaned or "")[:240],
            )
            return None

    def _parse_trivy_in_sandbox(self, vcs_adapter, path: str) -> list[dict] | None:
        script = (
            "import json, base64, sys\n"
            "out = []\n"
            "try:\n"
            f"    d = json.load(open('{path}'))\n"
            "    for result in d.get('Results', []):\n"
            "        for vuln in result.get('Vulnerabilities', []):\n"
            "            out.append({\n"
            "                'tool': 'trivy',\n"
            "                'type': 'CVE',\n"
            "                'id': vuln.get('VulnerabilityID', ''),\n"
            "                'title': vuln.get('Title', ''),\n"
            "                'severity': vuln.get('Severity', 'UNKNOWN'),\n"
            "                'package': vuln.get('PkgName', ''),\n"
            "                'version': vuln.get('InstalledVersion', ''),\n"
            "                'target': result.get('Target', ''),\n"
            "            })\n"
            "except Exception as e:\n"
            "    sys.stderr.write(str(e))\n"
            "b = base64.b64encode(json.dumps(out).encode()).decode()\n"
            "chunk = 1000\n"
            "n = (len(b) + chunk - 1) // chunk\n"
            "print(f'B64META|{n}|{len(b)}')\n"
            "[print(f'B64|{i}|{len(b[i*chunk:(i+1)*chunk])}|' + b[i*chunk:(i+1)*chunk]) for i in range(n)]\n"
        )
        result = self._run_python_script(
            vcs_adapter,
            label="trivy_parse",
            script=script,
            timeout=60,
        )
        if result.exit_code != 0:
            logger.warning("[trivy] parse failed: %s", result.stderr[:200])
            return None
        data = self._decode_b64_list(result.stdout or "", "trivy")
        if data is None:
            # Retry once in case PTY dropped chunk lines
            result = self._run_python_script(
                vcs_adapter,
                label="trivy_parse_retry",
                script=script,
                timeout=60,
            )
            if result.exit_code != 0:
                logger.warning("[trivy] parse retry failed: %s", result.stderr[:200])
                return None
            data = self._decode_b64_list(result.stdout or "", "trivy")
        return data

    def _parse_semgrep_in_sandbox(self, vcs_adapter, path: str) -> list[dict] | None:
        script = (
            "import json, base64, sys\n"
            "out = []\n"
            "try:\n"
            f"    d = json.load(open('{path}'))\n"
            "    for r in d.get('results', [])[:200]:\n"
            "        out.append({\n"
            "            'tool': 'semgrep',\n"
            "            'type': 'CODE_PATTERN',\n"
            "            'id': r.get('check_id', ''),\n"
            "            'title': (r.get('message', '') or '')[:200],\n"
            "            'severity': r.get('extra', {}).get('severity', r.get('severity', 'WARNING')),\n"
            "            'description': r.get('message', ''),\n"
            "            'file': r.get('path', ''),\n"
            "            'line': r.get('start', {}).get('line', 0),\n"
            "            'code': r.get('extra', {}).get('lines', ''),\n"
            "        })\n"
            "except Exception as e:\n"
            "    sys.stderr.write(str(e))\n"
            "b = base64.b64encode(json.dumps(out).encode()).decode()\n"
            "chunk = 1000\n"
            "n = (len(b) + chunk - 1) // chunk\n"
            "print(f'B64META|{n}|{len(b)}')\n"
            "[print(f'B64|{i}|{len(b[i*chunk:(i+1)*chunk])}|' + b[i*chunk:(i+1)*chunk]) for i in range(n)]\n"
        )
        result = self._run_python_script(
            vcs_adapter,
            label="semgrep_parse",
            script=script,
            timeout=60,
        )
        if result.exit_code != 0:
            logger.warning("[semgrep] parse failed: %s", result.stderr[:200])
            return None
        data = self._decode_b64_list(result.stdout or "", "semgrep")
        if data is None:
            result = self._run_python_script(
                vcs_adapter,
                label="semgrep_parse_retry",
                script=script,
                timeout=60,
            )
            if result.exit_code != 0:
                logger.warning("[semgrep] parse retry failed: %s", result.stderr[:200])
                return None
            data = self._decode_b64_list(result.stdout or "", "semgrep")
        return data

    def _decode_b64_list(self, raw_out: str, label: str) -> list[dict] | None:
        chunked = self._decode_b64_list_chunked(raw_out, label)
        if chunked is not None:
            return chunked

        cleaned = self._clean_pty(raw_out)
        b64_payload, _ = self._extract_b64(raw_out)
        if not b64_payload:
            b64_payload, _ = self._extract_b64(cleaned)
        if not b64_payload:
            logger.warning(
                "[scan] %s parse: missing b64 payload raw_len=%d cleaned_len=%d raw_sample=%r cleaned_sample=%r",
                label,
                len(raw_out or ""),
                len(cleaned or ""),
                (raw_out or "")[:200],
                (cleaned or "")[:200],
            )
            return None
        try:
            decoded = base64.b64decode(b64_payload)
        except Exception as exc:
            logger.warning(
                "[scan] %s parse: base64 decode error: %s raw_sample=%r",
                label,
                exc,
                (raw_out or "")[:200],
            )
            self._dump_parse_debug(label, (raw_out or "").encode())
            return None
        start = decoded.find(b"[")
        end = decoded.rfind(b"]")
        if start != -1 and end > start:
            decoded = decoded[start:end + 1]

        try:
            text = decoded.decode("utf-8")
            text = re.sub(r"[\x00-\x1f\x7f]", "", text)
            data = json.loads(text)
        except UnicodeDecodeError:
            try:
                text = decoded.decode("utf-8", errors="ignore")
                text = re.sub(r"[\x00-\x1f\x7f]", "", text)
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                logger.warning(
                    "[scan] %s parse error: %s decoded_sample=%r",
                    label,
                    exc,
                    decoded[:200],
                )
                self._dump_parse_debug(label, decoded)
                return None
        except json.JSONDecodeError as exc:
            logger.warning(
                "[scan] %s parse error: %s decoded_sample=%r",
                label,
                exc,
                decoded[:200],
            )
            self._dump_parse_debug(label, decoded)
            return None
        if not isinstance(data, list):
            return None
        return data

    def _decode_b64_list_chunked(self, raw_out: str, label: str) -> list[dict] | None:
        meta_match = re.search(r'B64META\|(\d+)\|(\d+)', raw_out or "")
        expected_chunks = int(meta_match.group(1)) if meta_match else None

        chunks: dict[int, str] = {}
        for match in re.finditer(r'B64\|(\d+)\|(\d+)\|([A-Za-z0-9+/=]+)', raw_out or ""):
            idx = int(match.group(1))
            expected_len = int(match.group(2))
            chunk = re.sub(r'[^A-Za-z0-9+/=]', '', match.group(3))
            if expected_len and len(chunk) != expected_len:
                continue
            chunks[idx] = chunk

        if not chunks:
            for match in re.finditer(r'B64\|(\d+)\|([A-Za-z0-9+/=]+)', raw_out or ""):
                idx = int(match.group(1))
                chunk = re.sub(r'[^A-Za-z0-9+/=]', '', match.group(2))
                chunks[idx] = chunk

        if not chunks:
            return None

        if expected_chunks is not None:
            missing = [i for i in range(expected_chunks) if i not in chunks]
            if missing:
                logger.warning("[scan] %s parse: missing %d/%d chunks", label, len(missing), expected_chunks)
                return None

        data = "".join(chunks[i] for i in sorted(chunks))
        if len(data) % 4 == 1:
            data = data[:-1]
        data += '=' * ((4 - len(data) % 4) % 4)
        try:
            decoded = base64.b64decode(data)
        except Exception as exc:
            logger.warning("[scan] %s parse: base64 decode error: %s", label, exc)
            self._dump_parse_debug(label, (raw_out or "").encode())
            return None

        start = decoded.find(b"[")
        end = decoded.rfind(b"]")
        if start != -1 and end > start:
            decoded = decoded[start:end + 1]

        try:
            text = decoded.decode("utf-8")
            text = re.sub(r"[\x00-\x1f\x7f]", "", text)
            data = json.loads(text)
        except UnicodeDecodeError:
            try:
                text = decoded.decode("utf-8", errors="ignore")
                text = re.sub(r"[\x00-\x1f\x7f]", "", text)
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                logger.warning("[scan] %s parse error: %s", label, exc)
                self._dump_parse_debug(label, decoded)
                return None
        except json.JSONDecodeError as exc:
            logger.warning("[scan] %s parse error: %s", label, exc)
            self._dump_parse_debug(label, decoded)
            return None
        if not isinstance(data, list):
            return None
        return data

    def _dump_parse_debug(self, label: str, decoded: bytes) -> None:
        try:
            dbg_dir = Path(__file__).resolve().parents[4] / "debug_output" / "source_security_scan"
            dbg_dir.mkdir(parents=True, exist_ok=True)
            dbg_file = dbg_dir / f"{label}_decoded_{int(time.time())}.txt"
            dbg_file.write_bytes(decoded)
            logger.warning("[scan] %s parse debug saved: %s", label, dbg_file)
        except Exception as exc:
            logger.warning("[scan] %s parse debug save failed: %s", label, exc)

    def _read_file_chunked(self, vcs_adapter, path: str, label: str, chunk_size: int = 2048) -> bytes:
        size = self._get_file_size(vcs_adapter, path, label)
        if size <= 0:
            return b""
        offset = 0
        parts: list[bytes] = []
        for _ in range(20000):
            if offset >= size:
                break
            read_expr = (
                "import base64,sys;"
                f"f=open('{path}','rb');f.seek({offset});"
                f"d=f.read({min(chunk_size, max(size - offset, 0))});"
                "sys.stdout.write('B64|'+str(len(d))+'|'+base64.b64encode(d).decode())"
            )
            result = self._run_python_script(
                vcs_adapter,
                label=f"{label}_read_{offset}",
                script=read_expr.replace(';', '\n'),
                timeout=20,
            )
            if result.exit_code != 0:
                logger.warning("[scan] %s read chunk failed: %s", label, result.stderr[:200])
                break
            match = re.findall(r'B64\|(\d+)\|([A-Za-z0-9+/=]+)', result.stdout or "")
            if not match:
                break
            size_str, data = match[-1]
            try:
                size = int(size_str)
            except ValueError:
                break
            if size <= 0:
                break
            if len(data) % 4 == 1:
                data = data[:-1]
            try:
                chunk = base64.b64decode(data)
            except Exception:
                break
            parts.append(chunk)
            offset += size
        combined = b"".join(parts)
        if len(combined) < size:
            logger.warning(
                "[scan] %s read incomplete: got=%d expected=%d",
                label,
                len(combined),
                size,
            )
        return combined

    def _get_file_size(self, vcs_adapter, path: str, label: str) -> int:
        check = self._run_python_script(
            vcs_adapter,
            label=f"{label}_size",
            script=(
                "import os\n"
                f"p = '{path}'\n"
                "print(os.path.getsize(p) if os.path.exists(p) else 0)\n"
            ),
            timeout=10,
        )
        try:
            return int((check.stdout or "").strip() or "0")
        except ValueError:
            return 0

    def _run_python_script(self, vcs_adapter, label: str, script: str, timeout: int):
        import uuid

        suffix = uuid.uuid4().hex[:8]
        script_name = f"/tmp/{label}_{suffix}.py"
        script_b64 = base64.b64encode(script.encode()).decode()
        write_expr = (
            f"open('{script_name}','wb')"
            f".write(__import__('base64').b64decode(b'{script_b64}'))"
        )
        vcs_adapter.exec(["python3", "-c", write_expr], timeout=20)
        return vcs_adapter.exec(["python3", script_name], timeout=timeout)

    def _decode_b64_json_chunked(self, raw_out: str, label: str) -> dict | None:
        chunks: dict[int, str] = {}
        for line in (raw_out or "").splitlines():
            if not line.startswith("B64|"):
                continue
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            try:
                idx = int(parts[1])
            except ValueError:
                continue
            chunk = re.sub(r'[^A-Za-z0-9+/=]', '', parts[2])
            chunks[idx] = chunk

        if not chunks:
            return self._decode_b64_json(raw_out, label)

        data = "".join(chunks[i] for i in sorted(chunks))
        if len(data) % 4 == 1:
            data = data[:-1]
        try:
            decoded = base64.b64decode(data)
        except Exception as exc:
            logger.warning("[scan] base64 decode error for %s: %s", label, exc)
            return None

        try:
            return json.loads(decoded.decode("utf-8"))
        except UnicodeDecodeError:
            try:
                return json.loads(decoded.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError as exc:
                logger.warning("[scan] json parse error for %s: %s", label, exc)
                return None
        except json.JSONDecodeError as exc:
            logger.warning("[scan] json parse error for %s: %s", label, exc)
            return None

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

            state = PipelineState(
                run_id="test-scan-001",
                user_id="test-user",
                repo_url=test_repo_url,
                vcs_adapter=adapter,
                config=PipelineConfig(
                    policy_profile="standard",
                    enable_transformation=False,
                    enable_migration=False,
                    enable_finops=False,
                    enable_qa=False,
                )
            )

            logger_main.info("[scan] Starting security scans...")
            logger_main.info("[scan]   - Trivy: Vulnerability scanning")
            logger_main.info("[scan]   - Semgrep: Pattern-based security scanning")
            logger_main.info("[scan]   - Joern: %s", "ENABLED" if state.config.policy_profile == "strict" else "DISABLED")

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
        pass


if __name__ == "__main__":
    asyncio.run(main())