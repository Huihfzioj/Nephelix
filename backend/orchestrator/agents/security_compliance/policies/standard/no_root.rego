# backend/orchestrator/agents/iac_security/policies/standard/no_root.rego

package nephelix

import future.keywords.in

deny[result] {
    resource := input.resource.aws_db_instance[name]
    resource.publicly_accessible == true

    result := {
        "rule_id":   "CUSTOM_NO_PUBLIC_RDS",
        "severity":  "HIGH",
        "resource":  name,
        "message":   "RDS instance must not be publicly accessible",
        "guideline": "Set publicly_accessible = false",
    }
}

deny[result] {
    resource := input.resource.aws_s3_bucket[name]
    not resource.server_side_encryption_configuration

    result := {
        "rule_id":   "CUSTOM_S3_ENCRYPTION",
        "severity":  "HIGH",
        "resource":  name,
        "message":   "S3 bucket must have server-side encryption enabled",
        "guideline": "Add server_side_encryption_configuration block",
    }
}

deny[result] {
    resource := input.resource.aws_security_group[name]
    ingress   := resource.ingress[_]
    ingress.cidr_blocks[_] == "0.0.0.0/0"
    ingress.from_port      <= 22
    ingress.to_port        >= 22

    result := {
        "rule_id":   "CUSTOM_NO_OPEN_SSH",
        "severity":  "CRITICAL",
        "resource":  name,
        "message":   "Security group allows unrestricted SSH (0.0.0.0/0:22)",
        "guideline": "Restrict SSH to known CIDR blocks only",
    }
}

deny[result] {
    resource := input.resource.aws_instance[name]
    not resource.iam_instance_profile

    result := {
        "rule_id":   "CUSTOM_EC2_NO_IAM",
        "severity":  "MEDIUM",
        "resource":  name,
        "message":   "EC2 instance has no IAM instance profile",
        "guideline": "Attach an IAM instance profile with least-privilege permissions",
    }
}