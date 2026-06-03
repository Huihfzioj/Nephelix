```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	setup_sandbox(setup_sandbox)
	code_intelligence(code_intelligence)
	source_security_scan(source_security_scan)
	cleanup_sandbox(cleanup_sandbox)
	security_approval(security_approval<hr/><small><em>__interrupt = before</em></small>)
	set_blocked(set_blocked)
	artifact_generator(artifact_generator)
	use_existing_artifacts(use_existing_artifacts)
	iac_generator(iac_generator)
	iac_security_scan(iac_security_scan)
	extraction_approval(extraction_approval<hr/><small><em>__interrupt = before</em></small>)
	cloud_selector(cloud_selector)
	architecture_proposer(architecture_proposer)
	architecture_approval(architecture_approval<hr/><small><em>__interrupt = before</em></small>)
	human_approval(human_approval<hr/><small><em>__interrupt = before</em></small>)
	observability(observability)
	finops(finops)
	__end__([<p>__end__</p>]):::last
	__start__ --> setup_sandbox;
	architecture_approval -. &nbsp;rejected&nbsp; .-> __end__;
	architecture_approval -. &nbsp;synthesize&nbsp; .-> artifact_generator;
	architecture_approval -. &nbsp;use_existing&nbsp; .-> use_existing_artifacts;
	architecture_proposer --> architecture_approval;
	artifact_generator --> iac_generator;
	cleanup_sandbox -. &nbsp;proceed&nbsp; .-> extraction_approval;
	cleanup_sandbox -. &nbsp;blocked&nbsp; .-> security_approval;
	cloud_selector --> architecture_proposer;
	code_intelligence --> cleanup_sandbox;
	extraction_approval -. &nbsp;skip&nbsp; .-> architecture_proposer;
	extraction_approval -. &nbsp;run&nbsp; .-> cloud_selector;
	finops --> human_approval;
	human_approval -. &nbsp;rejected&nbsp; .-> __end__;
	human_approval -. &nbsp;approved&nbsp; .-> observability;
	iac_generator -. &nbsp;exhausted&nbsp; .-> __end__;
	iac_generator -. &nbsp;continue&nbsp; .-> iac_security_scan;
	iac_security_scan -. &nbsp;exhausted&nbsp; .-> __end__;
	iac_security_scan -. &nbsp;continue&nbsp; .-> finops;
	iac_security_scan -. &nbsp;retry&nbsp; .-> iac_generator;
	security_approval -. &nbsp;override&nbsp; .-> extraction_approval;
	security_approval -. &nbsp;block&nbsp; .-> set_blocked;
	setup_sandbox --> code_intelligence;
	setup_sandbox --> source_security_scan;
	source_security_scan -. &nbsp;blocked&nbsp; .-> cleanup_sandbox;
	use_existing_artifacts --> iac_generator;
	observability --> __end__;
	set_blocked --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc

```