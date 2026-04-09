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
	qa_testing(qa_testing)
	source_security_scan(source_security_scan)
	cleanup_sandbox(cleanup_sandbox)
	iac_generator(iac_generator)
	iac_security_scan(iac_security_scan)
	cloud_selector(cloud_selector)
	human_approval(human_approval)
	observability(observability)
	finops(finops)
	__end__([<p>__end__</p>]):::last
	__start__ --> setup_sandbox;
	cleanup_sandbox --> cloud_selector;
	cloud_selector -. &nbsp;continue&nbsp; .-> iac_generator;
	code_intelligence --> cleanup_sandbox;
	human_approval -. &nbsp;rejected&nbsp; .-> __end__;
	human_approval -. &nbsp;approved&nbsp; .-> observability;
	iac_generator -. &nbsp;exhausted&nbsp; .-> __end__;
	iac_generator -. &nbsp;continue&nbsp; .-> iac_security_scan;
	iac_security_scan -. &nbsp;exhausted&nbsp; .-> __end__;
	iac_security_scan -. &nbsp;continue&nbsp; .-> human_approval;
	iac_security_scan -. &nbsp;retry&nbsp; .-> iac_generator;
	observability --> finops;
	qa_testing -. &nbsp;blocked&nbsp; .-> __end__;
	qa_testing -. &nbsp;continue&nbsp; .-> cleanup_sandbox;
	setup_sandbox --> code_intelligence;
	setup_sandbox --> qa_testing;
	setup_sandbox --> source_security_scan;
	source_security_scan -. &nbsp;blocked&nbsp; .-> __end__;
	source_security_scan -. &nbsp;continue&nbsp; .-> cleanup_sandbox;
	finops --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc

```