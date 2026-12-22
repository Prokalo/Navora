// Transport types only. Navora's Pydantic contracts in navora.contracts.agent stay canonical;
// every value crossing from here is re-validated by them.

class ContextTurn {
  source string
  kind string
  content string
}

class ToolRequest {
  call_id string
  name string
  arguments_json string @description("A JSON object holding the tool arguments")
}

class OrchestratorFinal {
  complexity_level "L1" | "L2" | "L3" @description("Match the complexity score: L1 for 0 <= score < 50, L2 for 50 <= score < 75, L3 for 75 <= score <= 100.")
  complexity_score float @description("Score from 0 to 100. Use the matching complexity level without rounding.")
  risk_assessment string
  execution_strategy string
}

class Finding {
  description string
  source_refs string[]
}

class Hypothesis {
  origin "child" | "parent" | "infrastructure" | "unknown"
  root_cause string
  affected_spec_ids string[]
  evidence_refs string[]
}

class ResearcherFinal {
  findings Finding[]
  sources string[]
  open_questions string[]
  hypotheses Hypothesis[]
}

class PlanStep {
  task_id string @description("A UUID version 4")
  task_name string
  objective string
  dependency_ids string[]
  success_criteria string[]
  requirement_keys string[]
  criterion_keys string[]
}

class PlanDependency {
  task_id string
  prerequisite_id string
}

class ChildProposal {
  key string
  spec_name string
  specification string
  complexity_level "L1" | "L2"
  depends_on string[]
  acceptance_criteria string[]
  requirement_keys string[]
  criterion_keys string[]
}

class PlannerFinal {
  steps PlanStep[]
  dependencies PlanDependency[]
  success_criteria string[]
  children ChildProposal[]
}

class BuilderFinal {
  artifacts string[]
  implementation_notes string[]
  self_check_passed bool
}

class Critique {
  description string
  severity "BLOCKER" | "WARNING" | "SUGGESTION"
  suggested_fix string?
}

class ReviewerFinal {
  approved bool
  critique Critique[]
}

// One decision per model cycle: tool_calls OR final OR needs_input. Python rejects anything else.
class OrchestratorDecision {
  tool_calls ToolRequest[]
  final OrchestratorFinal?
  needs_input string?
}

class ResearcherDecision {
  tool_calls ToolRequest[]
  final ResearcherFinal?
  needs_input string?
}

class PlannerDecision {
  tool_calls ToolRequest[]
  final PlannerFinal?
  needs_input string?
}

class BuilderDecision {
  tool_calls ToolRequest[]
  final BuilderFinal?
  needs_input string?
}

class ReviewerDecision {
  tool_calls ToolRequest[]
  final ReviewerFinal?
  needs_input string?
}
