# scripts/test_iac_security.py

import sys
import asyncio
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import os
os.environ["OPA_BIN"] = r"C:\opa\opa.exe"
from backend.orchestrator.agents.security_compliance.agent import SecurityAndComplianceAgent
from backend.shared.schemas.pipeline_state import (
    AuditReport,
    PipelineState,
    PipelineConfig,
    IaCOutput,
    CloudSelection,
    CloudProvider,
)
import subprocess

def make_state(
    terraform:  str = "",
    dockerfile: str = "",
    k8s:        dict = None,
    provider:   str = "aws",
    profile:    str = "standard",
    custom_policies: list[str] = None,
) -> PipelineState:
    return PipelineState(
        run_id  = "test-sec-001",
        user_id = "user-test",
        repo_url= "https://github.com/example/test",
        config  = PipelineConfig(
            policy_profile  = profile,
            custom_policies = custom_policies or [],
        ),
        cloud_selection = CloudSelection(
            recommended   = CloudProvider(provider),
            justification = "test",
        ),
        iac_output = IaCOutput(
            terraform_script = terraform,
            dockerfile       = dockerfile,
            k8s_manifests    = k8s or {},
            validation_passed= True,
        ),
    )


def print_report(label: str, report: AuditReport):
    status = "✓ PASSED" if report.compliance_passed else "✗ BLOCKED"
    print(f"\n{'='*60}")
    print(f"  {label}")
    print(f"  Status   : {status}")
    print(f"  Critical : {report.critical_count}")
    print(f"  High     : {report.high_count}")
    print(f"  Fixable  : {len(report.fixable_findings)}")
    print(f"  Unfixable: {len(report.unfixable_findings)}")

    if report.fixable_findings:
        print(f"\n  Fixable findings:")
        for f in report.fixable_findings:
            print(f"    [{f['severity']:8}] {f['rule_id']:25} {f['message'][:50]}")

    if report.unfixable_findings:
        print(f"\n  Unfixable findings:")
        for f in report.unfixable_findings:
            print(f"    [{f['severity']:8}] {f['rule_id']:25} {f['message'][:50]}")
    print(f"{'='*60}")


# ── Test cases ────────────────────────────────────────────────────────────────

# 1. Insecure Terraform — public RDS, no S3 encryption, open SSH
INSECURE_TERRAFORM = """
provider "aws" {
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}

resource "aws_s3_bucket" "data" {
  bucket = "my-data-bucket"
}

resource "aws_security_group" "web" {
  name        = "web-sg"
  description = "Web security group"

  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_db_instance" "db" {
  identifier           = "mydb"
  engine               = "postgres"
  engine_version       = "14"
  instance_class       = "db.t3.micro"
  allocated_storage    = 20
  username             = "admin"
  password             = "password123"
  publicly_accessible  = true
  skip_final_snapshot  = true
}
"""

# 2. Secure Terraform — should pass
SECURE_TERRAFORM = """
provider "aws" {
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}

resource "aws_s3_bucket" "data" {
  bucket = "my-secure-data-bucket-xyz"
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "data" {
  bucket = aws_s3_bucket.data.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_security_group" "web" {
  name        = "web-sg"
  description = "Web security group"

  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_db_instance" "db" {
  identifier              = "mydb"
  engine                  = "postgres"
  engine_version          = "14"
  instance_class          = "db.t3.micro"
  allocated_storage       = 20
  username                = "admin"
  password                = "password123"
  publicly_accessible     = false
  storage_encrypted       = true
  deletion_protection     = true
  skip_final_snapshot     = false
  final_snapshot_identifier = "mydb-final"
  multi_az                = true
}
"""

# 3. Insecure Dockerfile — runs as root, uses latest tag
INSECURE_DOCKERFILE = """
FROM python:latest
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
EXPOSE 8000
CMD ["python", "app.py"]
"""

# 4. Secure Dockerfile
SECURE_DOCKERFILE = """
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home appuser
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD curl -f http://localhost:8000/health || exit 1
CMD ["python", "app.py"]
"""

# 5. Insecure Kubernetes
INSECURE_K8S = {
    "deployment.yaml": """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
  namespace: default
spec:
  replicas: 1
  selector:
    matchLabels:
      app: app
  template:
    metadata:
      labels:
        app: app
    spec:
      containers:
      - name: app
        image: myapp:latest
        ports:
        - containerPort: 8000
"""
}

# 6. Secure Kubernetes
SECURE_K8S = {
    "deployment.yaml": """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
  namespace: production
spec:
  replicas: 2
  selector:
    matchLabels:
      app: app
  template:
    metadata:
      labels:
        app: app
    spec:
      containers:
      - name: app
        image: myapp:1.2.3
        ports:
        - containerPort: 8000
        resources:
          requests:
            cpu: "100m"
            memory: "128Mi"
          limits:
            cpu: "500m"
            memory: "512Mi"
        securityContext:
          runAsNonRoot: true
          runAsUser: 1000
          readOnlyRootFilesystem: true
          allowPrivilegeEscalation: false
          capabilities:
            drop: ["ALL"]
        livenessProbe:
          httpGet:
            path: /health
            port: 8000
          initialDelaySeconds: 10
        readinessProbe:
          httpGet:
            path: /health
            port: 8000
          initialDelaySeconds: 5
"""
}

# 7. GCP insecure
#GCP_INSECURE_TERRAFORM =
"""
provider "google" {
  project = "my-project"
  region  = "europe-west1"
}

resource "google_storage_bucket" "data" {
  name     = "my-bucket-xyz"
  location = "EU"
}

resource "google_sql_database_instance" "db" {
  name             = "mydb"
  database_version = "POSTGRES_14"
  region           = "europe-west1"

  settings {
    tier = "db-f1-micro"
    ip_configuration {
      ipv4_enabled = true
    }
  }
}
"""

# 8. Custom policy test (requires Ollama running)
CUSTOM_POLICY_TERRAFORM = """
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true

resource "aws_s3_bucket" "data" {
  bucket = "my-bucket-no-versioning"
}
"""


async def run_all_tests():
    print("\nIaC Security Agent — Manual Tests")
    print(f"checkov : {'available' if agent.checkov_available else 'NOT FOUND'}")
    print(f"trivy   : {'available' if agent.trivy_available   else 'NOT FOUND'}")
    print(f"opa     : {'available' if agent.opa_available     else 'NOT FOUND'}")

    tests = [
        ("1. Insecure Terraform (open SSH, public RDS, no S3 encryption)",
         make_state(terraform=INSECURE_TERRAFORM)),

        ("2. Secure Terraform — should pass",
         make_state(terraform=SECURE_TERRAFORM)),

        ("3. Insecure Dockerfile (root, latest tag)",
         make_state(dockerfile=INSECURE_DOCKERFILE)),

        ("4. Secure Dockerfile — should pass",
         make_state(dockerfile=SECURE_DOCKERFILE)),

        ("5. Insecure Kubernetes (no limits, no security context, default ns)",
         make_state(k8s=INSECURE_K8S)),

        ("6. Secure Kubernetes — should pass",
         make_state(k8s=SECURE_K8S)),

        #("7. GCP insecure Terraform",
         #make_state(terraform=GCP_INSECURE_TERRAFORM, provider="gcp")),

        ("8. All insecure combined",
         make_state(
             terraform  = INSECURE_TERRAFORM,
             dockerfile = INSECURE_DOCKERFILE,
             k8s        = INSECURE_K8S,
         )),

        ("9. Custom policy — S3 must have versioning (requires Ollama)",
         make_state(
             terraform       = CUSTOM_POLICY_TERRAFORM,
             custom_policies = ["all S3 buckets must have versioning enabled"],
         )),
    ]

    for label, state in tests:
        result = await agent.run(state)
        report = result.get("audit_report")
        if report:
            print_report(label, report)
        else:
            print(f"\n{'='*60}")
            print(f"  {label}")
            print(f"  ERROR: {result.get('error', 'unknown error')}")
            print(f"{'='*60}")


if __name__ == "__main__":
    agent = SecurityAndComplianceAgent()
    asyncio.run(run_all_tests())