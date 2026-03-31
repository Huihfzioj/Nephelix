import ast
import re
import json
import logging
from pathlib import Path
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

@dataclass
class CodeBlueprint:
    languages: list[str] = field(default_factory=list)
    primary_language: str = ""
    frameworks: dict[str, str] = field(default_factory=dict)
    package_managers: dict[str, str] = field(default_factory=dict)
    runtime_versions: dict[str, str] = field(default_factory=dict)
    architecture_type: str = "monolith"
    services: list[dict] = field(default_factory=list)
    entry_point: str = ""
    start_command: str = ""
    exposed_ports: list[int] = field(default_factory=list)
    dependencies: dict[str, str] = field(default_factory=list)
    dev_dependencies: dict[str, str] = field(default_factory=dict)
    required_env_vars: list[str] = field(default_factory=list)
    optional_env_vars: list[str] = field(default_factory=list)
    uses_database: bool = False
    database_type: str = ""
    uses_redis: bool = False
    uses_s3: bool = False
    uses_rabbitmq: bool = False
    uses_kafka: bool = False
    build_command: str = ""
    build_output_dir: str = ""
    health_endpoint: str = ""
    test_command: str = ""
    test_framework: str = ""
    has_dockerfile: bool = False
    has_compose: bool = False
    has_helm_chart: bool = False
    has_terraform: bool = False

SERVICE_IMPORTS = {
    "sqlalchemy": ("database", "postgres"),
    "asyncpg":   ("database", "postgres"),
    "psycopg2":  ("database", "postgres"),
    "pymysql":   ("database", "mysql"),
    "pymongo":   ("database", "mongodb"),
    "motor":     ("database", "mongodb"),
    "redis":     ("redis",    None),
    "aioredis":  ("redis",    None),
    "boto3":     ("s3",       None),
    "botocore":  ("s3",       None),
    "pika":      ("rabbitmq", None),
    "aio_pika":  ("rabbitmq", None),
    "aiokafka":  ("kafka",    None),
    "confluent_kafka": ("kafka", None),
}

SERVICE_IMPORTS = {
    "sqlalchemy": ("database", "postgres"),
    "asyncpg":   ("database", "postgres"),
    "psycopg2":  ("database", "postgres"),
    "pymysql":   ("database", "mysql"),
    "pymongo":   ("database", "mongodb"),
    "motor":     ("database", "mongodb"),
    "redis":     ("redis",    None),
    "aioredis":  ("redis",    None),
    "boto3":     ("s3",       None),
    "botocore":  ("s3",       None),
    "pika":      ("rabbitmq", None),
    "aio_pika":  ("rabbitmq", None),
    "aiokafka":  ("kafka",    None),
    "confluent_kafka": ("kafka", None),
}

class BlueprintExtractor:
    def __init__(self, repo_path: str ):
        self.root = Path(repo_path)

    def extract(self) -> CodeBlueprint:
        bp = CodeBlueprint()
        self.extract_package_files(bp)
        