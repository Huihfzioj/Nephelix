import json
import logging
from dataclasses import dataclass
from pathlib import Path
import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
from backend.shared.schemas.pipeline_state import ArchitectureReport, CloudSelection

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).parent.parent.parent.parent.parent
VECTOR_DB_PATH = str(_PROJECT_ROOT / "scripts" / "vector_db")
COLLECTION_NAME = "iac_knowledge_base"
EMBEDDING_MODEL = "sentence-transformers/all-mpnet-base-v2"

@dataclass
class ResourceResult:
    resource: str
    description: str 
    required_args: list[str]
    optional_args: list[str]
    dependencies: list[str]
    example_hcl: list[dict]
    score: float #cosine similarity score

@dataclass
class ModuleResult:
    source: str
    description: str
    provider: str
    score: float

@dataclass 
class RAGContext:
    query: str
    provider: str
    resources: list[ResourceResult]
    modules: list[ModuleResult]

class NaiveRAGRetriever:
    def __init__(self):
        embedding_fn = SentenceTransformerEmbeddingFunction(
            model_name=EMBEDDING_MODEL
        )
        client = chromadb.PersistentClient(path=VECTOR_DB_PATH)
        self.collection = client.get_collection(
            name=COLLECTION_NAME,
            embedding_function=embedding_fn
        )
        logger.info(
            f"[RAG_IaC_Generator] loaded collection {COLLECTION_NAME}"
        )

    def retrieve(self, architecture: ArchitectureReport, cloud: CloudSelection | None, n_resources: int = 6, n_modules: int = 3) -> RAGContext:
        provider = cloud.recommended if cloud else "aws"
        query = self.build_query(architecture, provider)
        logger.info(f"[RAG_IaC_Generator] query: {query}")
        resources = self.retrieve_resources(query, provider, n_resources)
        modules = self.retrieve_modules(query, provider, n_modules)
        logger.info(
            f"[RAG_IaC_Generator] retrieved {len(resources)} resources, {len(modules)} modules for provider = {provider}"
        )
        return RAGContext(
            query=query,
            provider=provider,
            resources=resources,
            modules=modules
        )
    
    def format_for_prompt(self, context: RAGContext) -> str:
        sections = []

        if context.resources:
            sections.append(self.format_resources(context.resources))
        if context.modules:
            sections.append(self.format_modules(context.modules))
        if not sections:
            return "No relevant documentation found."
        return "\n".join(sections)
    
    def build_query(self, architecture: ArchitectureReport, provider: str) -> str:
        parts = []

        if architecture.primary_language:
            parts.append(architecture.primary_language)
        
        framework = architecture.frameworks.get(architecture.primary_language, "")
        if framework:
            parts.append(framework)

        if architecture.architecture_type:
            parts.append(architecture.architecture_type)

        parts.append("application")

        if architecture.external_services:
            service_names = [s.name for s in architecture.external_services]
            parts.append(f"with {'and'.join(service_names)}")

        if architecture.exposed_ports:
            parts.append(f"on port {architecture.exposed_ports[0]}")

        parts.append(f"deployed on {provider}")

        return " ".join(parts)
    
    def retrieve_resources(self, query: str, provider: str, n: int) -> list[ResourceResult]:
        try:
            results = self.collection.query(
                query_texts=[query],
                n_results=n,
                where={"$and": [
                    {"provider": {"$eq": provider}},
                    {"type": {"$eq": "resource"}}
                ]}
            )
        except Exception as e:
            logger.error(f"[RAG_IaC_Generator] resource retrieval failed: {e}")
            return []
        
        resources = []
        for i, meta in enumerate(results["metadatas"][0]):
            # Safely parse JSON fields with fallback to empty values
            try:
                required_args = json.loads(meta.get("required_args", "[]"))
            except (json.JSONDecodeError, ValueError):
                logger.warning(f"[RAG_IaC_Generator] failed to parse required_args for {meta.get('resource', 'unknown')}")
                required_args = []
            
            try:
                optional_args = json.loads(meta.get("optional_args", "[]"))
            except (json.JSONDecodeError, ValueError):
                logger.warning(f"[RAG_IaC_Generator] failed to parse optional_args for {meta.get('resource', 'unknown')}")
                optional_args = []
            
            try:
                dependencies = json.loads(meta.get("dependencies", "[]"))
            except (json.JSONDecodeError, ValueError):
                logger.warning(f"[RAG_IaC_Generator] failed to parse dependencies for {meta.get('resource', 'unknown')}")
                dependencies = []
            
            try:
                example_hcl = json.loads(meta.get("named_examples", "[]"))
            except (json.JSONDecodeError, ValueError):
                logger.warning(f"[RAG_IaC_Generator] failed to parse named_examples for {meta.get('resource', 'unknown')}")
                example_hcl = []
            
            resources.append(ResourceResult(
                resource      = meta.get("resource", ""),
                description   = meta.get("description", ""),
                required_args = required_args,
                optional_args = optional_args,
                dependencies  = dependencies,
                example_hcl   = example_hcl,
                score         = results["distances"][0][i],
            ))
        return resources 
    
    def retrieve_modules(self, query: str, provider: str, n: int) -> list[ModuleResult]:
        try:
            results = self.collection.query(
                query_texts = [query],
                n_results   = n,
                where       = {"$and": [
                    {"provider": {"$eq": provider}},
                    {"type":     {"$eq": "module"}},
                ]},
            )
        except Exception as e:
            logger.error(f"[RAG_IaC_Generator] module retrieval failed: {e}")
            return []
        
        modules = []
        for i, meta in enumerate(results["metadatas"][0]):
            modules.append(ModuleResult(
                source      = meta.get("source", ""),
                description = meta.get("description", ""),
                provider    = meta.get("provider", ""),
                score       = results["distances"][0][i],
            ))
        return modules
    
    def format_resources(self, resources: list[ResourceResult]) -> str:
        lines = [
        "## Relevant Terraform Resources",
        "Use these as the structural basis for your generated configuration.",
        "",
        ]
        for r in resources:
            lines.append(f"### `{r.resource}`")
            if r.description:
                lines.append(r.description)
            if r.required_args:
                lines.append(f"**Required:** `{'`, `'.join(r.required_args)}`")
            if r.dependencies:
                lines.append(f"**Also requires:** `{'`, `'.join(r.dependencies)}`")

            # Render each named example with its title
            for ex in r.example_hcl:
                lines.append(f"\n**{ex['title']}**")
                lines.append(f"```hcl\n{ex['code']}\n```")

            lines.append(f"*Relevance: {1 - r.score:.2%}*")
            lines.append("")
        return "\n".join(lines)
    
    def format_modules(self, modules: list[ModuleResult]) -> str:
        lines = [
            "## Reference Modules",
            "Consider these verified community modules as structural references.",
            "",
        ]

        for m in modules:
            lines.append(f"- **`{m.source}`** — {m.description}")

        return "\n".join(lines)